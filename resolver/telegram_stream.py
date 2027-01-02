"""Bounded parallel Telegram streaming manager.

Exports ParallelTelegramStreamManager providing bounded, fair, deduplicated,
and prefetching parallel block downloads with LRU caching and strict RAM bounds.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
import logging
import math
import time
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Optional,
    Set,
    Tuple,
)

from common.transfer_priority import transfer_role
from resolver.buffer_evidence import (
    SampleRecord,
    SourceEvidence,
    assess_source_evidence,
    reserve_window,
)
from resolver.buffer_hysteresis import ReserveHysteresis
from resolver.transfer_metrics import (
    begin_provider_attempt,
    current_provider_attempt,
    end_provider_attempt,
    get_transfer_metrics,
    note_provider_attempt_stalled,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StreamBufferPlan:
    """Adaptive per-stream buffer sizing computed from bitrate, link stability, and memory."""

    buffer_seconds: float
    read_ahead_blocks: int
    stream_workers: int
    reason: str
    desired_reason: str = ""


class _CacheEntry:
    __slots__ = ("data", "size", "expires_at", "stored_at", "pinned_count", "served", "role")

    def __init__(self, data: bytes, expires_at: float, role: str = "playback",
                 stored_at: Optional[float] = None):
        self.data: bytes = data
        self.size: int = len(data)
        self.expires_at: float = expires_at
        # When these bytes last came off the provider, on the same monotonic clock
        # ``stream`` opened on. Separates a repeat read (resident before the reader
        # arrived) from this stream's own read-ahead arriving just ahead of it.
        self.stored_at: float = time.monotonic() if stored_at is None else stored_at
        self.pinned_count: int = 0
        # True once any consumer received a slice — eviction before this is unused.
        self.served: bool = False
        self.role: str = role


class _IdleTracker:
    """SEEK76 + SEEK79: per-stream idle tracking guard.

    Encapsulates playback stream open/yield/close notification so the
    ``stream`` method stays within the cyclomatic complexity lint limit.
    Background streams are no-ops (excluded from idle measurement).

    SEEK79 B2: ``mode`` selects "parallel" (default) or "sequential" stream
    registration for idle_measurement reporting.
    SEEK79 B3: ``note_fetch_start()`` marks the generator as actively fetching
    (demand_in_flight=True) so demand-driven bytes are not counted as idle.
    """

    __slots__ = ("_metrics", "_enabled", "_mode")

    def __init__(self, metrics, background: bool, mode: str = "parallel") -> None:
        self._metrics = metrics
        self._enabled = not background
        self._mode = mode
        if self._enabled:
            metrics.note_playback_stream_open(mode=mode)

    def note_fetch_start(self) -> None:
        """SEEK79 B3: generator resumed, about to acquire the next block."""
        if self._enabled:
            self._metrics.note_playback_fetch_start()

    def note_yield(self) -> None:
        if self._enabled:
            self._metrics.note_playback_yield()

    def close(self) -> None:
        if self._enabled:
            self._metrics.note_playback_stream_close(mode=self._mode)
            self._enabled = False


class _SupersededWindowStopped(Exception):
    """Internal signal: a retired reader reached a block it must not fetch.

    Raised under the manager lock inside ``_acquire_block``, so "stop or fetch" is
    decided in the same critical section that attaches demand to a job: an entry
    that expired or was evicted between the block-boundary check and the acquire
    can no longer turn into a provider request for an abandoned window.
    """


class _AttemptDied(Exception):
    """Internal signal: the attempt a reader awaited was cancelled, not delayed.

    A block retired by a seek has its provider call cancelled, and that attempt ends
    cancelled for *every* reader waiting on it.  Whoever demanded the block afterwards
    must not inherit that death, so the wait reports it and ``_acquire_block`` demands
    the block again -- on a fresh attempt, or as a cleanly finished stream.
    """


class _Consumer:
    """Handle for one live reader of a stream window.

    ``_Job.consumers`` is keyed by identity, so the class deliberately defines no
    ``__eq__``/``__hash__``. ``superseded`` records that the playback session moved
    to a different window; the generator notices it at its next block boundary
    instead of re-opening the window it was just evicted from.
    """

    __slots__ = ("superseded", "session_id", "block_index", "tracks")

    def __init__(self, session_id: Optional[str] = None, tracks_position: bool = True) -> None:
        self.superseded: bool = False
        # Whether this reader may say where the film is being watched.  A technical read of the same
        # key -- an MP4 view head block, a tail-index pump -- is bytes *about* the file, and its
        # offset is nowhere the viewer is.
        self.tracks: bool = bool(tracks_position)
        # The session this reader streams for, carried onto the blocks it opens so an
        # abandoned transfer can be named afterwards.
        self.session_id: Optional[str] = session_id
        # The block this reader is drinking from, so an answer given for the session describes
        # the region the viewer is in.  ``None`` until a window is opened for it.
        self.block_index: Optional[int] = None


# Cause strength for an abandoned read.  A block retired by a jump is routinely also
# preempted for a slot and released by a teardown, and the order those land in is a
# scheduling accident: the strongest cause has to win, or a supersession that really
# interrupted a transfer gets booked as unattributed abandonment.
_CANCEL_CAUSE_RANK = {"seek": 3, "preempt": 2, "teardown": 1}

#: How many playback sessions keep a post-cancel transfer number.  A viewer touches a
#: handful of sessions a day, and an incident is read within hours, so the oldest
#: evict first: a session that is dropped reports "not measured", never a stale sum.
_SESSION_CANCEL_BYTES_TRACKED = 256

#: Marks a session id that turned out to name more than one stream, so its number can
#: never be read back as one viewer's transfer.
_SESSION_CANCEL_AMBIGUOUS = object()

#: How often a running reader re-cuts its plan (:meth:`stream`), in blocks.  The same stride is
#: the distance that reader is allowed to have travelled without that counting as a seek: a
#: refresh walks the file, it does not jump through it.
_PLAN_REFRESH_STRIDE_BLOCKS = 4


class _Job:
    __slots__ = (
        "key",
        "cache_key",
        "block_index",
        "offset",
        "length",
        "fetch_fn",
        "priority",
        "created_at",
        "future",
        "consumers",
        "demand_consumers",
        "fetch_task",
        "reserved_bytes",
        "started",
        "account_id",
        "background",
        "metrics_role",
        "preempted",
        "cancel_reason",
        "cause_booked_attempt",
        "pin_owned",
        "abandoned",
        "cancel_ordered",
        "session_id",
        "shared_served",
        "shared_paid",
        "stored_at",
    )

    def __init__(
        self,
        key: str,
        block_index: int,
        offset: int,
        length: int,
        fetch_fn: Callable[[int, int], Awaitable[bytes]],
        priority: int,
        cache_key: Optional[str] = None,
        account_id: Optional[str] = None,
        background: bool = False,
    ):
        self.key: str = key
        self.cache_key: str = cache_key or key
        self.block_index: int = block_index
        self.offset: int = offset
        self.length: int = length
        self.fetch_fn = fetch_fn
        self.background: bool = bool(background)
        # SEEK72 D4: immutable metrics role set at creation. Promotion
        # (background→playback) changes scheduling priority but must NOT
        # retroactively change which role bucket received the provider payload.
        self.metrics_role: str = "background" if background else "playback"
        # Viewer demand 0 < viewer prefetch 1 < background demand 2 < background prefetch 3.
        self.priority: int = (2 if self.background else 0) if priority == 0 else (
            3 if self.background else 1)
        self.preempted: bool = False
        # Why the fetch was cancelled: only "seek" counts as post-seek transfer saved.
        self.cancel_reason: Optional[str] = None
        # The attempt whose abandoned bytes were already split by cause.  A block two
        # readers share is fetched once, so the counters follow the attempt and never a
        # release: otherwise one interrupted read would be credited once per consumer.
        self.cause_booked_attempt: Optional[Any] = None
        self.created_at: float = time.monotonic()
        # Readiness signal only: never holds block bytes, so completed jobs
        # retained in registered_jobs cannot keep evicted blocks alive.
        self.future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.future.add_done_callback(self._consume_future_exception)
        self.consumers: Set[object] = set()
        self.demand_consumers: Set[object] = set()
        # Readers whose completion pin (_store_fetched_block_locked) has not been
        # claimed by the reader nor returned by _release_consumer_locked yet.  A pin
        # is owned by exactly one reader, so releasing one can never drop another's.
        self.pin_owned: Set[object] = set()
        self.fetch_task: Optional[asyncio.Task] = None
        self.reserved_bytes: int = 0
        self.started: bool = False
        self.account_id: Optional[str] = account_id
        # No reader wants this block anymore (seek or disconnect). A retry must
        # never start for an abandoned job; a fresh consumer clears the flag.
        self.abandoned: bool = False
        # A cancellation was ordered for this attempt, so its future can only end
        # cancelled.  Unlike ``abandoned``, this is not revivable: the transport is dying.
        self.cancel_ordered: bool = False
        # The playback session whose window opened this block, which is what lets an
        # abandoned transfer be named rather than only totalled.  A block two sessions
        # share is fetched once, so it is booked to the one that opened it.
        self.session_id: Optional[str] = None
        # Readers whose block this trip actually delivered, and the signature of the
        # one of them the paid trip is charged to.  Savings are booked on delivery (see
        # ``_book_shared_serve``), so a join whose fetch failed, was abandoned or never
        # reached its reader is not in here at all.  Both die with the job.
        self.shared_served: Set[object] = set()
        self.shared_paid: Optional[Tuple[str, str, Optional[str], Optional[str]]] = None
        self.stored_at: Optional[float] = None

    @staticmethod
    def _consume_future_exception(fut: asyncio.Future) -> None:
        if not fut.cancelled():
            fut.exception()


def _validate_stream_request(
    key: str, offset: int, length: Optional[int], total: int,
) -> None:
    if not key or not isinstance(key, str):
        raise ValueError(f"Invalid stream key: {key!r}")
    if offset < 0:
        raise ValueError(f"offset must be non-negative, got {offset}")
    if length is not None and length < 0:
        raise ValueError(f"length must be non-negative, got {length}")
    if total < 0:
        raise ValueError(f"total must be non-negative, got {total}")


def _stream_identity(
    key: str, job_key: Optional[str], account_id: Optional[str],
) -> Tuple[Optional[str], str]:
    """``(account, queue key)`` for one reader.

    A caller may reuse one ``job_key`` across accounts. The queue slot, the worker caps
    and the shared-fetch index are all per-account, so a queue key that drops the account
    would let two accounts meet on one attempt. Where the caller already passes
    ``job_key == account_id`` (the provider does) the key stays exactly as it was.

    The queue key is a scheduling identity, never a task identity: with the provider's
    ``job_key == account_id`` every reader of one account gets the same key, so sharing
    attribution reads the reader off ``_task_signature``, not off this key.
    """
    effective_account_id = account_id or job_key
    if job_key and account_id and account_id != job_key:
        return effective_account_id, f"{key}::{account_id}::{job_key}"
    if job_key:
        return effective_account_id, f"{key}::{job_key}"
    return effective_account_id, key


def _task_signature(
    account_id: Optional[str], job_key: Optional[str], background: bool,
    playback_session_id: Optional[str],
) -> Tuple[str, str, Optional[str], Optional[str]]:
    """What identifies one *reader* (not its queue slot) for sharing attribution.

    Compared in process only and never logged: the ledger books byte counts, and a
    ``None`` session says "not provable", which the report has to publish as
    unmeasured rather than as a zero.
    """
    return (
        account_id or job_key or "",
        "background" if background else "playback",
        job_key,
        playback_session_id or None,
    )


def _validate_fetched_block(job: _Job, data: object) -> bytes:
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(f"fetch must return bytes, got {type(data).__name__}")
    data = bytes(data)
    if len(data) != job.length:
        raise RuntimeError(
            f"Exact fetch length mismatch for {job.key} block {job.block_index} "
            f"(offset {job.offset}): expected {job.length} bytes, got {len(data)} bytes"
        )
    return data


def _retry_policy():
    """Provider failure classification and backoff, shared with the MTProto layer.

    Imported lazily: ``resolver.providers.__init__`` pulls in telethon, and this
    manager must stay importable without a provider installed.
    """
    import resolver.providers.telegram_retry as telegram_retry

    return telegram_retry


class ParallelTelegramStreamManager:
    """Bounded parallel streaming manager with LRU cache, prefetch, and fairness."""
    def __init__(  # noqa: C901 - parallel manager wiring
        self,
        *,
        workers: int = 3,
        global_workers: int = 6,
        block_size: int = 524288,
        read_ahead_bytes: int = 33554432,
        max_cache_bytes: int = 134217728,
        cache_ttl_seconds: float = 120,
        account_workers: Optional[int] = None,
        download_timeout_seconds: float = 300.0,
        timeout_retries: int = 1,
        error_retries: int = 2,
        block_resume_budget_seconds: float = 60.0,
        demand_wait_deadline_seconds: float = 120.0,
        resource_governor: Optional[Any] = None,
    ):
        if workers <= 0:
            raise ValueError(f"workers must be > 0, got {workers}")
        if global_workers <= 0:
            raise ValueError(f"global_workers must be > 0, got {global_workers}")
        if block_size <= 0:
            raise ValueError(f"block_size must be > 0, got {block_size}")
        if read_ahead_bytes < 0:
            raise ValueError(f"read_ahead_bytes must be >= 0, got {read_ahead_bytes}")
        if max_cache_bytes < block_size:
            raise ValueError(
                f"max_cache_bytes ({max_cache_bytes}) must be >= block_size ({block_size})"
            )
        if cache_ttl_seconds <= 0:
            raise ValueError(f"cache_ttl_seconds must be > 0, got {cache_ttl_seconds}")
        if account_workers is not None and account_workers <= 0:
            raise ValueError(f"account_workers must be > 0, got {account_workers}")
        if download_timeout_seconds <= 0:
            raise ValueError(f"download_timeout_seconds must be > 0, got {download_timeout_seconds}")
        if timeout_retries < 0:
            raise ValueError(f"timeout_retries must be >= 0, got {timeout_retries}")
        if error_retries < 0:
            raise ValueError(f"error_retries must be >= 0, got {error_retries}")
        if block_resume_budget_seconds <= 0:
            raise ValueError(
                f"block_resume_budget_seconds must be > 0, got {block_resume_budget_seconds}")
        if demand_wait_deadline_seconds <= 0:
            raise ValueError(
                f"demand_wait_deadline_seconds must be > 0, got {demand_wait_deadline_seconds}")

        self.workers: int = min(workers, global_workers)
        self.global_workers: int = global_workers
        self.account_workers: Optional[int] = (
            min(account_workers, global_workers) if account_workers is not None else None
        )
        self.block_size: int = block_size
        self.max_cache_bytes: int = max_cache_bytes
        # Cap read ahead to cache budget
        self.read_ahead_bytes: int = min(read_ahead_bytes, max_cache_bytes)
        self.cache_ttl_seconds: float = float(cache_ttl_seconds)
        self.download_timeout_seconds: float = float(download_timeout_seconds)
        self.timeout_retries: int = int(timeout_retries)
        self.error_retries: int = int(error_retries)
        # A budget, not a count: attempts stop when the wall clock runs out.
        self.block_resume_budget_seconds: float = float(block_resume_budget_seconds)
        self.demand_wait_deadline_seconds: float = float(demand_wait_deadline_seconds)
        self.resource_governor = resource_governor
        # Fetch tasks abandoned because the provider stopped honouring
        # cancellation; bounded so a dead connection cannot pile up forever.
        self._orphan_fetches: "set[asyncio.Task]" = set()

        self._cache: OrderedDict[Tuple[str, int], _CacheEntry] = OrderedDict()
        self._current_cache_bytes: int = 0
        self._reserved_inflight_bytes: int = 0

        self._lock: asyncio.Lock = asyncio.Lock()
        self._mem_cond: asyncio.Condition = asyncio.Condition(self._lock)

        self._jobs: Dict[Tuple[str, int], _Job] = {}
        # One in-flight fetch per (account, block), whichever job key asked for it.
        # ``_jobs`` is keyed by ``(job_key, block)`` while the bytes live under
        # ``(key, block)``, so without this index two tasks of the same account reading
        # the same window each pay the provider for the identical block. The account is
        # part of the key on purpose: an attempt is never handed to another account.
        self._fetches_by_block: Dict[Tuple[str, str, int], _Job] = {}
        self._running_jobs_by_key: Dict[str, int] = defaultdict(int)
        self._running_jobs_by_account: Dict[str, int] = defaultdict(int)
        self._active_workers: int = 0
        self._worker_tasks: Set[asyncio.Task] = set()
        self._closed: bool = False
        self._ewma_throughput_bps: Optional[float] = None
        self._key_throughput_bps: OrderedDict[str, float] = OrderedDict()
        # How much delivery the transfer path actually observed, per film and for the process.
        # The averages above say what the link was doing, these say how many blocks that claim
        # rests on and when the last of them landed, so a window is not sized from an average
        # nobody has renewed.  Written only where the averages are written.  Each per-film record
        # also carries the position its samples were taken at and the cushion that position was
        # handed, so a block arriving from elsewhere in the file -- a fetch that outlived a seek, a
        # prewarm of another region, the ranges a decided view reads -- stays a reading of the link
        # instead of re-entitling the window the viewer left behind.
        self._key_rate_samples: OrderedDict[str, SampleRecord] = OrderedDict()
        self._ewma_record: SampleRecord = SampleRecord()
        self._key_instability: OrderedDict[str, float] = OrderedDict()
        self._key_worker_limits: Dict[str, int] = {}
        self._active_streams_by_key: Dict[str, int] = defaultdict(int)
        # Every live reader of a playback session, keyed by its consumer token.  A
        # session can hold several overlapping Range requests at once (Media3 opens
        # parallel connections under one X-Playback-Session-Id), so a seek has to
        # retire each window the session left behind, not only the most recent one.
        self._session_streams: Dict[
            Tuple[str, str], Dict[object, Tuple[Dict[Tuple[str, int], _Job], int, int]]
        ] = {}
        self._cancelled_post_seek_jobs: int = 0
        self._cancelled_post_seek_bytes: int = 0
        self._abandoned_cancel_bytes: int = 0
        # Provider bytes a playback session caused to be pulled after it stopped
        # wanting them, per session.  Absent means "nothing was booked for this
        # session", which is not the same claim as zero, so the reader returns None.
        # value: (stream key, bytes) while the id names one film, or the ambiguous
        # sentinel once it turns out to name more than one.
        self._session_cancel_bytes: OrderedDict[str, Any] = OrderedDict()
        # Per-file bitrate of the position being watched and which files have a live
        # viewer, so the advice answers for that item instead of an arbitrary default.
        self._key_bitrate_bps: OrderedDict[str, int] = OrderedDict()
        self._viewing_streams: OrderedDict[str, int] = OrderedDict()
        # Which film each playback session is on, recorded where the window itself is
        # recorded.  A player asks for advice once, before its first Range, so the route
        # needs the binding the transfer path already keeps: without it the answer is the
        # reserve of whichever key streamed last, no matter whose film that was.
        self._session_items: OrderedDict[str, str] = OrderedDict()
        self._reserve = ReserveHysteresis.from_governor(resource_governor)

    def _evict_unpinned_locked(self, needed_bytes: int) -> None:
        """Evict unpinned entries until we can accommodate needed_bytes."""
        now = time.monotonic()
        metrics = get_transfer_metrics()

        def _drop(k: Tuple[str, int], entry: _CacheEntry) -> None:
            self._cache.pop(k)
            self._current_cache_bytes -= entry.size
            self.on_eviction(k[0], k[1], entry.size)
            if not entry.served:
                metrics.add_evicted_unused(entry.size, entry.role)

        # 1. Clean expired unpinned entries
        for k in list(self._cache.keys()):
            entry = self._cache[k]
            if entry.pinned_count == 0 and entry.expires_at <= now:
                _drop(k, entry)

        # 2. Evict LRU unpinned entries until under budget
        for k in list(self._cache.keys()):
            if (
                self._current_cache_bytes
                + self._reserved_inflight_bytes
                + needed_bytes
                <= self.max_cache_bytes
            ):
                break
            entry = self._cache[k]
            if entry.pinned_count == 0:
                _drop(k, entry)

    def _background_limit_locked(self) -> int:
        # Keep viewer slots available while background work is queued.
        reserve = min(2, max(0, self.global_workers - 1))
        base = max(1, self.global_workers - reserve)
        if self.resource_governor is not None:
            return self.resource_governor.background_limit(base)
        from common.adaptive_throttle import background_blocked_by_disk
        return 0 if background_blocked_by_disk() else base

    def _background_running_locked(self) -> int:
        return sum(1 for j in self._jobs.values() if j.started and j.background)

    def _can_start_job_locked(self, j: _Job) -> bool:
        key_limit = min(self.workers, self._key_worker_limits.get(j.key, self.workers))
        if self._running_jobs_by_key[j.key] >= key_limit:
            return False
        if (self.account_workers is not None and j.account_id
                and self._running_jobs_by_account[j.account_id] >= self.account_workers):
            return False
        if j.background and self._background_running_locked() >= self._background_limit_locked():
            return False
        return True

    def _preempt_prefetch_locked(self) -> bool:
        """Free a worker slot held by prefetch when a viewer demand block is waiting."""
        from common import transfer_priority

        if not transfer_priority.priority_enabled():
            return False
        waiting_demand = [
            j for j in self._jobs.values()
            if not j.started and len(j.consumers) > 0 and j.priority == 0
        ]
        if not waiting_demand:
            return False
        demand_keys = {j.key for j in waiting_demand}
        prefetches = [
            j for j in self._jobs.values()
            if j.started and j.priority in (1, 3) and j.fetch_task is not None
            and not j.fetch_task.done()
        ]
        if not prefetches:
            return False
        prefetches.sort(key=lambda j: (
            0 if j.key not in demand_keys else 1, -j.priority, j.created_at))
        victim = prefetches[0]
        victim.preempted = True
        self._note_cancel_cause(victim, "preempt")
        victim.fetch_task.cancel()
        return True

    def _maybe_start_workers(self) -> None:
        if self._closed:
            return
        while self._active_workers < self.global_workers:
            unstarted = [
                j for j in self._jobs.values()
                if not j.started and len(j.consumers) > 0
            ]
            if not unstarted:
                break
            can_run = any(self._can_start_job_locked(j) for j in unstarted)
            if not can_run:
                break
            self._active_workers += 1
            task = asyncio.create_task(self._worker_loop())
            self._worker_tasks.add(task)
            task.add_done_callback(self._worker_tasks.discard)
        if self._active_workers >= self.global_workers:
            self._preempt_prefetch_locked()

    async def _worker_loop(self) -> None:
        try:
            while not self._closed:
                job_to_run: Optional[_Job] = None
                async with self._lock:
                    candidates = [
                        j for j in self._jobs.values()
                        if not j.started and len(j.consumers) > 0
                        and self._can_start_job_locked(j)
                    ]
                    if not candidates:
                        # No runnable unstarted jobs
                        break

                    # Demand (0) first, then fewer active jobs by account for fairness,
                    # then fewer active jobs by stream, then created_at
                    candidates.sort(
                        key=lambda j: (
                            j.priority,
                            self._running_jobs_by_account[j.account_id] if j.account_id else 0,
                            self._running_jobs_by_key[j.key],
                            j.created_at,
                        )
                    )

                    for cand in candidates:
                        needed = cand.length
                        self._evict_unpinned_locked(needed)
                        if (
                            self._current_cache_bytes
                            + self._reserved_inflight_bytes
                            + needed
                            <= self.max_cache_bytes
                        ):
                            self._reserved_inflight_bytes += needed
                            cand.reserved_bytes = needed
                            cand.started = True
                            self._running_jobs_by_key[cand.key] += 1
                            if cand.account_id:
                                self._running_jobs_by_account[cand.account_id] += 1
                            job_to_run = cand
                            break

                    if job_to_run is None:
                        # Memory constrained: release the lock (via Condition.wait) and wait
                        # briefly for a block to complete. asyncio.timeout is used instead of
                        # asyncio.wait_for so that lock state is correctly restored on
                        # cancellation (C-3; asyncio.wait_for had a bug pre-3.12 / CPython #86296).
                        try:
                            async with asyncio.timeout(0.1):
                                await self._mem_cond.wait()
                        except TimeoutError:
                            pass
                        continue

                await self._execute_job(job_to_run)
        finally:
            async with self._lock:
                self._active_workers -= 1
                if not self._closed:
                    self._maybe_start_workers()

    async def _execute_job(self, job: _Job) -> None:  # noqa: C901 - fetch/resume state machine
        data: Optional[bytes] = None
        exc: Optional[BaseException] = None
        start_time = time.monotonic()
        # Resume is bounded by wall clock, not only by an attempt count: a provider
        # blip can be survived, but the retry loop itself can never become the
        # no-progress path it is meant to fix.
        deadline = start_time + max(self.block_resume_budget_seconds,
                                    self.download_timeout_seconds)
        timeout_allowance = 1 + self.timeout_retries
        error_allowance = 1 + self.error_retries
        seen_timeout = 0
        seen_error = 0
        preempted = False
        metrics = get_transfer_metrics()
        role = job.metrics_role
        try:
            if not await self._block_still_wanted(job):
                exc = asyncio.CancelledError()
                return
            while True:
                data, exc, dropped, attempt = await self._run_fetch_attempt(job, deadline)
                if dropped > 0:
                    # Bytes the provider sent for an attempt that delivered
                    # nothing: pulled, counted, never handed to a reader.
                    metrics.add_provider_dropped(dropped, role)
                if exc is None:
                    if seen_timeout or seen_error:
                        # TGMON2812: the block landed only after a resume, so the
                        # window can show recovery separately from raw retries.
                        metrics.note_provider_event(role, "resume")
                    break
                if isinstance(exc, asyncio.CancelledError):
                    # Preemption ends an attempt exactly as often as a jump does and
                    # used to break ahead of this line, so the split by cause happens
                    # first and the break reason stays a scheduling matter.
                    self._account_cancelled_bytes(job, dropped, attempt)
                    if job.preempted:
                        preempted = True
                    break
                if job.preempted:
                    preempted = True
                    break
                if isinstance(exc, asyncio.TimeoutError):
                    seen_timeout += 1
                else:
                    seen_error += 1
                async with self._lock:
                    self._bump_instability_locked(job.cache_key, 1.0)
                delay = self._resume_delay(
                    exc, seen_timeout, seen_error, deadline,
                    timeout_allowance, error_allowance)
                # TGMON2812: "retry exhausted" means the allowance was spent on a
                # failure this loop would otherwise have resumed, not a fatal
                # class (file reference, flood refusal) that was never retryable.
                allowance_spent = (
                    seen_timeout >= timeout_allowance
                    if isinstance(exc, asyncio.TimeoutError)
                    else seen_error >= error_allowance
                )
                if delay is None or not await self._block_still_wanted(job):
                    if delay is None and allowance_spent:
                        metrics.note_provider_event(role, "retry_exhausted")
                    break
                metrics.note_provider_event(role, "retry")
                logger.warning(
                    "Block fetch for %s block %s failed (%s: %s); resuming from "
                    "offset %d in %.1fs (timeouts %d/%d, errors %d/%d)",
                    job.key, job.block_index, type(exc).__name__, exc, job.offset, delay,
                    seen_timeout, timeout_allowance, seen_error, error_allowance,
                )
                await asyncio.sleep(delay)
                # The backoff sleep is exactly where a seek or a client disconnect
                # lands, and it can arrive with no fetch in flight to cancel. The
                # abandon flag, not the cancellation, is what ends the block here.
                if not await self._block_still_wanted(job):
                    break
                if job.preempted:
                    preempted = True
                    break
        finally:
            job.fetch_task = None
            async with self._lock:
                if preempted:
                    self._release_preempted_job_locked(job)
                else:
                    self._release_job_locked(job)
                    if exc is None and data is not None:
                        self._store_fetched_block_locked(job, data, start_time)
                    else:
                        self._fail_job_locked(job, exc)
                self._mem_cond.notify_all()
                self._maybe_start_workers()
            self._update_resident_gauge()

    async def _run_fetch_attempt(
        self, job: _Job, deadline: float
    ) -> tuple[Optional[bytes], Optional[BaseException], int, Any]:
        """One provider attempt: (data, exc, dropped_bytes, attempt holder).

        A block is only ever fetched at its own offset with its exact length, and
        nothing is cached before ``_validate_fetched_block`` accepts it, so a
        resumed attempt can neither duplicate nor skip bytes nor store a tail.
        """
        # Bind the attempt to this job's role for provider payload accounting.
        # begin/end wrap create_task so the fetch task shares the Attempt holder
        # by reference (context copy keeps the same object).
        attempt_token = begin_provider_attempt()
        attempt = current_provider_attempt()
        with transfer_role(job.metrics_role):
            fetch_task = asyncio.create_task(job.fetch_fn(job.offset, job.length))
        job.fetch_task = fetch_task
        wait_seconds = max(0.001, min(self.download_timeout_seconds,
                                      deadline - time.monotonic()))
        try:
            done, _ = await asyncio.wait({fetch_task}, timeout=wait_seconds)
        except asyncio.CancelledError:
            self._detach_fetch(job, fetch_task, attempt_token)
            raise
        if not done:
            # The provider stopped answering *and* stopped honouring cancellation.
            # Waiting longer would pin this worker slot, and with it every reader
            # queued behind it, so the attempt is abandoned instead: its bytes are
            # booked when it dies and can never reach the cache. The same marker is
            # what lets the dying read report itself as an aborted stall rather than
            # a viewer leaving — the manager's wait expires before the read's own
            # deadline, so nothing else here would ever see the difference.
            note_provider_attempt_stalled()
            self._detach_fetch(job, fetch_task, attempt_token)
            return None, asyncio.TimeoutError(
                f"Block fetch timed out after {self.download_timeout_seconds}s"), 0, attempt
        job.fetch_task = None
        try:
            raw = fetch_task.result()
            data = _validate_fetched_block(job, raw)
        except BaseException as exc:
            dropped = end_provider_attempt(attempt_token)
            return None, exc, dropped, attempt
        end_provider_attempt(attempt_token)
        return data, None, 0, attempt

    def _detach_fetch(
        self, job: _Job, fetch_task: "asyncio.Task", attempt_token: Any
    ) -> None:
        """Give up waiting on a fetch task without pretending it finished."""
        payload = current_provider_attempt()
        end_provider_attempt(attempt_token)
        job.fetch_task = None
        fetch_task.cancel()
        self._orphan_fetches.add(fetch_task)

        def _reap(task, holder=payload, role=job.metrics_role, j=job):
            self._orphan_fetches.discard(task)
            dropped = holder.bytes if holder is not None else 0
            # One read of the dying attempt's ledger feeds both counters, so the cause
            # split and the dropped total cannot disagree, and the cause is whatever the
            # job stands on here: a jump that landed after the wait was abandoned is
            # still why nobody will ever serve this block.
            self._account_cancelled_bytes(j, dropped, holder)
            get_transfer_metrics().add_provider_dropped(dropped, role)

        fetch_task.add_done_callback(_reap)
        count = len(self._orphan_fetches)
        # Every orphan holds a task (and a full block buffer) the event loop
        # cannot reclaim yet. Reaching the pool size means workers are being lost
        # to a provider that ignores teardown, which is worth a warning.
        if count >= self.global_workers:
            logger.warning(
                "%d Telegram block fetches are still dying after cancellation; "
                "the provider is not honouring stream teardown", count)
        else:
            logger.debug("%d Telegram block fetches pending teardown", count)

    async def _block_still_wanted(self, job: _Job) -> bool:
        """Whether a retry may start: live manager, live readers, no supersession.

        Checked under the manager lock so a seek or a client disconnect that lands
        while an attempt is timing out stops the next attempt instead of racing it.
        """
        async with self._lock:
            if self._closed or job.abandoned or not job.consumers:
                job.abandoned = True
                self._forget_job_locked(job)
                return False
            return True

    def _resume_delay(
        self,
        exc: BaseException,
        seen_timeout: int,
        seen_error: int,
        deadline: float,
        timeout_allowance: int,
        error_allowance: int,
    ) -> Optional[float]:
        """Seconds to wait before the next attempt, or None to give up."""
        policy = _retry_policy()
        if isinstance(exc, asyncio.TimeoutError):
            if seen_timeout >= timeout_allowance:
                return None
        elif seen_error >= error_allowance or not policy.is_retryable_block(exc):
            return None
        now = time.monotonic()
        flood = policy.flood_wait_seconds(exc)
        if flood is not None and flood > 0:
            # Telegram's full wait is honoured, never shortened or jittered, and
            # never started when it cannot still fit: a flood the reader would
            # have to sit through is reported instead of turning into an
            # open-ended stall.
            if flood > policy.MAX_FLOOD_WAIT_SECONDS:
                logger.warning(
                    "Telegram asks for a %.0fs flood wait; ending the block fetch", flood)
                return None
            if now + flood >= deadline:
                logger.warning(
                    "Telegram asks for a %.0fs flood wait that does not fit the "
                    "%.0fs resume budget; ending the block fetch",
                    flood, self.block_resume_budget_seconds)
                return None
            return flood
        # One ramp across mixed failures: a timeout followed by a reset must not
        # restart the backoff at the base delay.
        delay = policy.retry_delay(exc, max(1, seen_timeout + seen_error))
        if now + delay >= deadline:
            return None
        return delay

    def _note_cancel_cause(self, job: _Job, reason: str) -> None:
        """Record why this read is being abandoned, strongest cause first.

        A jump, a slot steal and a teardown routinely reach one shared block in an order
        the scheduler picks, so last-write-wins let a teardown erase the seek that
        ordered the cancel and hand its bytes to the unattributed counter.
        """
        current = job.cancel_reason
        if current is None or _CANCEL_CAUSE_RANK.get(reason, 0) > (
                _CANCEL_CAUSE_RANK.get(current, 0)):
            job.cancel_reason = reason

    def _account_cancelled_bytes(self, job: _Job, dropped: int, attempt: Any = None) -> None:
        """The only writer of the two cancel counters: one attempt, one number, once.

        Only a superseded seek counts as transfer avoided. ``dropped`` is the bytes the
        provider ledger recorded for this attempt and nothing else -- never
        ``job.length`` -- so a read interrupted before it transferred anything books
        zero here and the rest of its block is avoidance, not traffic. ``attempt`` is
        the ledger object itself, which makes a second booking of the same read a no-op:
        the block two readers share is fetched once, so it is counted once too.

        Called from the worker task and from an orphan's done callback, neither of which
        awaits between the two counter updates, so no other writer can interleave here.
        """
        if attempt is not None and job.cause_booked_attempt is attempt:
            return
        job.cause_booked_attempt = attempt
        if dropped <= 0:
            return
        if job.cancel_reason == "seek":
            self._cancelled_post_seek_bytes += dropped
        else:
            self._abandoned_cancel_bytes += dropped
        if job.session_id:
            self._book_session_cancel_bytes(job.session_id, job.key, dropped)

    def _book_session_cancel_bytes(self, session_id: str, marker: str, dropped: int) -> None:
        """Accumulate one session's abandoned transfer, or retire the id as ambiguous.

        The session name is the client's, so two viewers or one viewer who started a new
        session can arrive under the same string. Blocks are fetched once per film, so an
        id that shows up on a second stream key cannot be one session's transfer, and
        adding the two would bill a stranger's bytes to whoever reports first. Such an id
        is retired instead: both sessions then read "not measured", which is what the
        server actually knows.
        """
        booked = self._session_cancel_bytes.get(session_id)
        if booked is _SESSION_CANCEL_AMBIGUOUS:
            return
        if booked is not None and booked[0] != marker:
            self._session_cancel_bytes[session_id] = _SESSION_CANCEL_AMBIGUOUS
        else:
            previous = 0 if booked is None else booked[1]
            self._session_cancel_bytes[session_id] = (marker, previous + dropped)
        self._session_cancel_bytes.move_to_end(session_id)
        while len(self._session_cancel_bytes) > _SESSION_CANCEL_BYTES_TRACKED:
            self._session_cancel_bytes.popitem(last=False)

    def session_post_cancel_bytes(self, playback_session_id: Optional[str]) -> Optional[int]:
        """Transfer this session caused the provider to finish after it stopped caring.

        ``None`` means the server booked nothing for this session -- it is not a zero,
        and a caller must not write one: a session that ended cleanly and a session
        whose cancel cost three megabytes have to stay distinguishable.  The number is
        the same evidence the process-wide ``cancelled_post_seek_bytes`` and
        ``abandoned_cancel_bytes`` counters carry, split by the session that owns the
        abandoned window, so the two cannot disagree about a byte.
        """
        if not playback_session_id:
            return None
        booked = self._session_cancel_bytes.get(playback_session_id)
        if booked is None or booked is _SESSION_CANCEL_AMBIGUOUS:
            return None
        return booked[1]

    def _update_resident_gauge(self) -> None:
        get_transfer_metrics().set_cache_resident_bytes(self._current_cache_bytes)

    def _release_preempted_job_locked(self, job: _Job) -> None:
        """Return a preempted prefetch job to the queue without losing consumers.

        If the last consumer was released while the preemption cancellation
        was still in flight (``_release_consumer_locked`` saw ``started=True``
        and kept the job), the job would otherwise stay in ``_jobs`` forever
        with zero consumers — a zombie entry leaking ``fetch_fn`` and queue
        state on every repeated seek+preempt cycle.  Drop it here instead.
        """
        if job.key in self._running_jobs_by_key:
            self._running_jobs_by_key[job.key] -= 1
            if self._running_jobs_by_key[job.key] <= 0:
                self._running_jobs_by_key.pop(job.key, None)
        if job.account_id and job.account_id in self._running_jobs_by_account:
            self._running_jobs_by_account[job.account_id] -= 1
            if self._running_jobs_by_account[job.account_id] <= 0:
                self._running_jobs_by_account.pop(job.account_id, None)
        if job.reserved_bytes > 0:
            self._reserved_inflight_bytes = max(0, self._reserved_inflight_bytes - job.reserved_bytes)
            job.reserved_bytes = 0
        job.started = False
        job.preempted = False
        if len(job.consumers) == 0:
            # No consumer survived the preemption window: remove the job
            # entirely rather than parking a zombie in the queue.
            self._forget_job_locked(job)
            if not job.future.done():
                job.future.cancel()

    def _forget_job_locked(self, job: _Job) -> None:
        """Drop this job from the queue, and only this job.

        An abandoned attempt can outlive its queue slot: by the time its worker
        finishes, a fresh job for the same block may already own the key. Popping
        blindly would strand the newcomer with no worker and no waiter.
        """
        if self._jobs.get((job.key, job.block_index)) is job:
            self._jobs.pop((job.key, job.block_index), None)
        if job.account_id:
            shared = self._fetches_by_block.get((job.account_id, job.cache_key,
                                                 job.block_index))
            if shared is job:
                del self._fetches_by_block[(job.account_id, job.cache_key,
                                            job.block_index)]

    def _deliverable_attempt_locked(self, job_map_key: Tuple[str, int]) -> Optional[_Job]:
        """The queued attempt for this block, but only while it can still deliver.

        Joining a live trip is the whole point of the shared transport, and a demand pin
        legitimately revives a block whose earlier reader merely walked away.  An attempt
        whose cancellation was already ordered is different: it ends cancelled and takes
        the playback of whoever joins it down with it, so such a block needs its own trip.
        """
        job = self._jobs.get(job_map_key)
        if job is None or job.cancel_ordered:
            return None
        if job.future.done() and job.future.cancelled():
            return None
        return job

    def _shared_fetch_locked(self, job_key: str, cur_blk: int, key: str,
                             account_id: Optional[str],
                             blk_len: int) -> Optional[_Job]:
        """The attempt another task of this account already has running for this block.

        Only a fetch still on its way is reusable. A finished attempt left its bytes in
        the cache (or lost them to eviction), an abandoned one must not gain a reader, and
        a job that left the queue cannot be woken -- each of those needs a fresh attempt,
        exactly as it did before. The length check is what makes the join safe on content:
        two readers of one block ask for the same bytes only while their totals agree.
        """
        if not account_id:
            return None
        job = self._fetches_by_block.get((account_id, key, cur_blk))
        if (
            job is None or job.key == job_key or job.future.done()
            or job.abandoned or job.cancel_ordered
        ):
            return None
        if job.length != blk_len:
            return None
        if self._jobs.get((job.key, job.block_index)) is not job:
            return None
        return job

    def _release_job_locked(self, job: _Job) -> None:
        if job.key in self._running_jobs_by_key:
            self._running_jobs_by_key[job.key] -= 1
            if self._running_jobs_by_key[job.key] <= 0:
                self._running_jobs_by_key.pop(job.key, None)

        if job.account_id and job.account_id in self._running_jobs_by_account:
            self._running_jobs_by_account[job.account_id] -= 1
            if self._running_jobs_by_account[job.account_id] <= 0:
                self._running_jobs_by_account.pop(job.account_id, None)

        if job.reserved_bytes > 0:
            self._reserved_inflight_bytes = max(0, self._reserved_inflight_bytes - job.reserved_bytes)
            job.reserved_bytes = 0

        self._forget_job_locked(job)

    def _bump_instability_locked(self, key: str, delta: float) -> None:
        cur = self._key_instability.get(key, 0.0)
        self._key_instability[key] = min(10.0, cur + delta)
        self._key_instability.move_to_end(key)
        while len(self._key_instability) > 128:
            self._key_instability.popitem(last=False)

    def _record_block_rate_locked(
        self, key: str, size: int, elapsed_s: float, block_index: Optional[int] = None
    ) -> None:
        if size <= 0:
            return
        if not math.isfinite(float(elapsed_s)):
            # A clock that returned nan or inf is not a measurement: divided into the block size
            # it becomes the clamp rate below, which the policy would then have to believe.
            return
        rate_bps = (float(size) * 8.0) / max(0.005, float(elapsed_s))
        now = time.monotonic()
        if self._ewma_throughput_bps is None:
            self._ewma_throughput_bps = rate_bps
        else:
            self._ewma_throughput_bps = 0.35 * rate_bps + 0.65 * self._ewma_throughput_bps
        self._ewma_record.note(rate_bps, now)
        prev = self._key_throughput_bps.get(key)
        self._key_throughput_bps[key] = (
            rate_bps if prev is None else (0.4 * rate_bps + 0.6 * prev)
        )
        self._key_throughput_bps.move_to_end(key)
        record = self._key_rate_samples.get(key)
        if record is None:
            record = self._key_rate_samples[key] = SampleRecord()
        record.note(rate_bps, now, block_index)
        self._key_rate_samples.move_to_end(key)
        while len(self._key_throughput_bps) > 128:
            evicted, _ = self._key_throughput_bps.popitem(last=False)
            # A rate outlives its record only if the record is dropped with it: an average with no
            # bookkeeping behind it is the uninstrumented case, which the policy believes.
            self._key_rate_samples.pop(evicted, None)
        if key in self._key_instability:
            decayed = self._key_instability[key] * 0.8
            if decayed < 0.05:
                self._key_instability.pop(key, None)
            else:
                self._key_instability[key] = decayed

    def _governor_snapshot_safe(self) -> Optional[dict]:
        if self.resource_governor is None:
            return None
        try:
            snap = self.resource_governor.snapshot()
            return snap if isinstance(snap, dict) else None
        except Exception:
            return None

    def note_position_change(self, key: str, block_index: int, travel: int = 0) -> bool:
        """Start a new position generation for ``key`` when this demand leaves the prefetched one.

        Called before the plan for a fresh reader is computed, because the plan is the thing that
        has to know: a reader that lands where nothing has been delivered is sized from the blocks
        delivered where the *last* reader sat.  The distance is the cushion that reader was handed
        (:meth:`resolver.buffer_evidence.SampleRecord.note_window`, recorded from its committed
        plan) and not the largest window this manager could address: a demand further away than the
        bytes a viewer can still be holding is a jump wherever the configured ceiling happens to
        fall.  A resume, a step back inside the cushion or a reconnect one block on keeps its
        evidence; a seek to another region is recognised as one even when it is far short of the
        read-ahead ceiling.

        ``travel`` is distance the asking reader is allowed to have covered on its own since the
        series was anchored -- the stride of a plan refresh, which walks the file rather than
        jumping through it.  A refreshing reader that is further away than the cushion plus that
        stride is standing where another reader put the anchor, so it has to open its own series
        instead of booking its bytes into someone else's.

        The new generation is anchored at the block that was asked for, so a fetch that was already
        on its way from the position being left stays a reading of the link rather than becoming the
        first sample of the new place -- and rather than dragging the anchor back with it, which is
        what made the next demand of the new region look like another seek.

        Locking: like every other planner helper this runs outside ``self._lock``, and being
        synchronous it cannot have a delivery interleave the read and the re-anchor. It moves a
        position and no byte, which is why none of what that lock guards is involved.
        """
        if not key:
            return False
        record = self._key_rate_samples.get(key)
        if record is None or record.block_index is None:
            # No delivery of this film is on the books, so there is no position to have left and no
            # stale evidence for a shallower window to be bought with.
            return False
        horizon = record.window_blocks or max(1, self.read_ahead_bytes // self.block_size)
        if abs(int(block_index) - record.block_index) <= horizon + max(0, int(travel)):
            return False
        record.reanchor(block_index, horizon)
        return True

    def _session_position(self, key: str,
                          playback_session_id: Optional[str]) -> Optional[int]:
        """The block this session's live reader is at, or ``None`` if no reader says so.

        Maximal rather than most-recent: one session legitimately holds several overlapping
        windows (Media3 opens parallel connections under one id), and a hint sized for the region
        the farthest of them has reached cannot be wrong about the one behind it -- the deep end of
        the film is what the answer must not claim to have measured.
        """
        if not key or not playback_session_id:
            return None
        positions = [token.block_index for token in
                     self._session_streams.get((key, playback_session_id), {})
                     if getattr(token, "block_index", None) is not None]
        return max(positions) if positions else None

    def _note_position_window(self, key: str, block_index: int, blocks: int) -> None:
        """Record where the reader of ``key`` sits and how far its cushion now reaches.

        Anchoring is a demand-side fact: the bytes that land afterwards prove a position, they do
        not define one.  Called for a viewer plan only -- a background pull has no viewer to place.
        """
        record = self._key_rate_samples.get(key) if key else None
        if record is not None:
            record.note_window(block_index, blocks)

    def _source_evidence(
        self,
        key: str,
        declared_bitrate_bps: Optional[int],
        position_block: Optional[int] = None,
    ) -> SourceEvidence:
        """What this item's declared bitrate and this link's measured rate are currently worth.

        Read outside the transfer lock on purpose, like the averages it qualifies: a torn reading
        costs one refreshed plan, and the plan is recomputed on every fourth block anyway.
        ``position_block`` is the block the plan being cut will serve; naming it makes the position
        claim belong to the reader asking instead of to whoever last delivered.
        """
        own = self._key_throughput_bps.get(key) if key else None
        return assess_source_evidence(
            declared_bitrate_bps=declared_bitrate_bps,
            own_rate_bps=own,
            own_record=(self._key_rate_samples.get(key) if (key and own is not None) else None),
            process_rate_bps=self._ewma_throughput_bps,
            process_record=self._ewma_record,
            now=time.monotonic(),
            asking_block=position_block,
        )

    def compute_stream_buffer_plan(
        self,
        *,
        key: str = "",
        bitrate_bps: Optional[int] = None,
        background: bool = False,
        gov_snapshot: Optional[dict] = None,
        position_block: Optional[int] = None,
    ) -> StreamBufferPlan:
        """Select buffer seconds, read-ahead blocks, and workers dynamically."""
        default_blocks = self.read_ahead_bytes // self.block_size
        if background or default_blocks <= 0:
            return StreamBufferPlan(12.0, default_blocks, self.workers, "background" if background else "disabled")

        snap = gov_snapshot if gov_snapshot is not None else self._governor_snapshot_safe()
        mem_util = snap.get("memory_utilization") if isinstance(snap, dict) else None
        cache_util = (
            float(self._current_cache_bytes + self._reserved_inflight_bytes)
            / float(max(1, self.max_cache_bytes))
        )
        instability = self._key_instability.get(key, 0.0) if key else 0.0
        evidence = self._source_evidence(key, bitrate_bps, position_block)

        high_mem = (mem_util is not None and mem_util >= 0.85) or cache_util >= 0.85
        medium_mem = (mem_util is not None and mem_util >= 0.65) or cache_util >= 0.65

        # Preserve exact defaults when no adaptive signals are present.
        if (
            evidence.bitrate_bps is None
            and not high_mem
            and not medium_mem
            and instability <= 0.2
        ):
            return StreamBufferPlan(
                16.0, default_blocks, self.workers, evidence.untrusted_bitrate_reason()
            )

        window = reserve_window(evidence, instability=instability, workers=self.workers)
        target_seconds, stream_workers, reason = (
            window.buffer_seconds, window.stream_workers, window.reason
        )

        if high_mem:
            target_seconds = min(target_seconds, 8.0)
            stream_workers = min(stream_workers, 1 if cache_util >= 0.9 else 2)
            max_blocks = max(1, min(default_blocks, 4))
            reason = "memory_pressure"
        elif medium_mem:
            target_seconds = min(target_seconds, 20.0)
            avail = max(self.block_size, int((self.max_cache_bytes - self._current_cache_bytes) * 0.5))
            max_blocks = max(1, min(default_blocks, avail // self.block_size))
            reason = "balanced_memory"
        else:
            max_blocks = default_blocks

        target_bytes = int((evidence.sizing_bitrate_bps() / 8.0) * target_seconds)
        blocks = max(1, min(max_blocks, (target_bytes + self.block_size - 1) // self.block_size))
        return StreamBufferPlan(
            buffer_seconds=round(target_seconds, 1),
            read_ahead_blocks=blocks,
            stream_workers=max(1, min(self.workers, stream_workers)),
            reason=reason,
        )

    def _reserve_ceiling_blocks(self) -> int:
        """Blocks still unwritten by the in-flight reservation; the viewer always keeps one.

        Resident bytes are deliberately not subtracted: the ring is LRU and unpinned
        blocks are expected to make room, so counting them here would starve the
        reserve whenever the cache happens to be full.
        """
        default_blocks = max(1, self.read_ahead_bytes // self.block_size)
        free = self.max_cache_bytes - self._reserved_inflight_bytes
        return max(1, min(default_blocks, free // self.block_size))

    def committed_stream_buffer_plan(
        self,
        *,
        key: str = "",
        bitrate_bps: Optional[int] = None,
        background: bool = False,
        gov_snapshot: Optional[dict] = None,
        position_block: Optional[int] = None,
    ) -> StreamBufferPlan:
        """Desired plan with hysteresis applied; background sizing is left untouched."""
        plan = self.compute_stream_buffer_plan(
            key=key, bitrate_bps=bitrate_bps, background=background,
            gov_snapshot=gov_snapshot, position_block=position_block,
        )
        if background or not self._reserve.enabled or plan.read_ahead_blocks <= 0:
            return plan
        held = self._reserve.commit(
            key,
            buffer_seconds=plan.buffer_seconds,
            read_ahead_blocks=plan.read_ahead_blocks,
            stream_workers=plan.stream_workers,
            reason=plan.reason,
            ceiling_blocks=self._reserve_ceiling_blocks(),
        )
        return StreamBufferPlan(
            buffer_seconds=held.buffer_seconds,
            read_ahead_blocks=held.read_ahead_blocks,
            stream_workers=held.stream_workers,
            reason=held.reason,
            desired_reason=plan.reason,
        )

    def _viewer_stream_buffer_plan(
        self,
        key: str,
        bitrate_bps: Optional[int],
        background: bool,
        gov_snapshot: Optional[dict],
        start_block: int,
        tracks_position: bool = True,
    ) -> StreamBufferPlan:
        """Committed plan for one position, recording the item under watch.

        A helper rather than inline branches: ``stream`` already sits on the C901
        ceiling, so every new decision here belongs outside its body.
        """
        if background:
            return self.committed_stream_buffer_plan(
                key=key, bitrate_bps=bitrate_bps, background=background, gov_snapshot=gov_snapshot,
            )
        self.note_playback_item(key, bitrate_bps)
        if not tracks_position:
            # The bytes a viewer will never watch: deciding an MP4 view reads the head of the stored
            # file, and the tail pump reads its end.  Sized with no claim on a position, because the
            # alternative was letting a technical offset end the generation of the reader that is
            # actually watching -- which is a deeper window and more workers, paid for by a seek that
            # nobody made.
            return self.committed_stream_buffer_plan(
                key=key, bitrate_bps=bitrate_bps, background=background, gov_snapshot=gov_snapshot,
            )
        # Named before the plan, not after it: the window this reader is handed is the correction
        # the seek needs, and a background pull is not the viewer moving.
        self.note_position_change(key, start_block)
        plan = self.committed_stream_buffer_plan(
            key=key, bitrate_bps=bitrate_bps, background=background, gov_snapshot=gov_snapshot,
            position_block=start_block,
        )
        # ... and the cushion that plan handed out is what the next demand is measured against.
        self._note_position_window(key, start_block, plan.read_ahead_blocks)
        return plan

    def note_playback_item(self, key: str, bitrate_bps: Optional[int]) -> None:
        """Remember the item under watch so the advice answers for its bitrate."""
        if not key:
            return
        if bitrate_bps:
            self._key_bitrate_bps[key] = int(bitrate_bps)
            self._key_bitrate_bps.move_to_end(key)
            while len(self._key_bitrate_bps) > 128:
                self._key_bitrate_bps.popitem(last=False)

    def _session_item(self, playback_session_id: Optional[str]) -> Optional[str]:
        """The film a playback session is on, as the server watched it open.

        The binding is recorded where the window is recorded, so a name supplied on the
        advice route can never rename what a session is pulling bytes for.  The scan over
        live windows covers a session whose entry has already left the bounded map.
        """
        if not playback_session_id:
            return None
        key = self._session_items.get(playback_session_id)
        if key:
            return key
        for stream_key, session in reversed(self._session_streams):
            if session == playback_session_id:
                return stream_key
        return None

    def _note_session_item_locked(self, playback_session_id: str, key: str) -> None:
        """One film per playback session, the most recent opening winning."""
        if self._session_items.get(playback_session_id) == key:
            self._session_items.move_to_end(playback_session_id)
            return
        self._session_items[playback_session_id] = key
        while len(self._session_items) > 64:
            self._session_items.popitem(last=False)

    def _advice_target(
        self,
        *,
        playback_session_id: Optional[str] = None,
    ) -> Tuple[str, Optional[int], bool, str]:
        """(key, bitrate, watching, scope) for the item the advice has to answer for.

        ``scope`` says whose film the numbers describe: ``session`` is the film this
        session has bytes in, ``global`` is the process-wide fallback for a caller that
        named no session or opened no window yet.  A caller cannot name a film of its own
        here: a stream key belongs to the server's vocabulary, and answering an outside
        name would let one viewer read another's traffic off the reserve it is handed.
        """
        if playback_session_id:
            watched = self._session_item(playback_session_id)
            if watched:
                return (
                    watched, self._key_bitrate_bps.get(watched),
                    bool(self._viewing_streams.get(watched)), "session",
                )
            # A named session with nothing on screen does not borrow another viewer's
            # film: the fallback answer is the one that admits it is unbound.
            return "", None, False, "global"
        for key in reversed(self._viewing_streams):
            if self._viewing_streams.get(key):
                return key, self._key_bitrate_bps.get(key), True, "global"
        key = next(reversed(self._key_bitrate_bps), "")
        return key, (self._key_bitrate_bps.get(key) if key else None), False, "global"

    def _reserve_scope(self, key: str) -> Tuple[str, int]:
        """(scope, live items): how many films the process-wide reserve is holding.

        Named apart from ``advice_scope`` when the session binding landed.  ``advice_scope``
        answers *whose* film the numbers describe (``session``/``global``); this answers how
        many films are live in the process (``idle``/``item``/``global``).  One live film
        makes the reserve about that film; several make it a global hint about whichever was
        watched last (rev824 §"Advice globalny").
        """
        live = [watched for watched, count in self._viewing_streams.items() if count]
        if not live:
            return "idle", 0
        if len(live) == 1 and live[0] == key:
            return "item", 1
        return "global", len(live)

    def get_adaptive_advice(
        self,
        *,
        bitrate_bps: Optional[int] = None,
        playback_session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return client buffering recommendations aligned with server telemetry.

        ``playback_session_id`` is the session the asking player will stream under.  The
        film the answer describes is the one the transfer path recorded for that session,
        which is what stops a second viewer of an account from being handed the reserve the
        first one's film needed.
        """
        key, item_bitrate, watching, scope = self._advice_target(
            playback_session_id=playback_session_id,
        )
        bound = scope == "session" and bool(key)
        reserve_scope, live_items = self._reserve_scope(key)
        gov_snap = self._governor_snapshot_safe()
        desired = self.compute_stream_buffer_plan(
            key=key, bitrate_bps=bitrate_bps or item_bitrate, gov_snapshot=gov_snap,
        )
        if watching:
            # ``position_block`` is the viewer's own block, not a name the caller can point at: the
            # record a film holds may have been anchored by some other reader of it, and a plan cut
            # for no position is believed wherever that anchor happens to reach.  A session that
            # named nothing (or whose reader has not opened a window yet) keeps the whole-film answer.
            plan = self.committed_stream_buffer_plan(
                key=key, bitrate_bps=bitrate_bps or item_bitrate, gov_snapshot=gov_snap,
                position_block=self._session_position(key, playback_session_id),
            )
        else:
            # Nobody is playing, so this call is observation: a client polling capabilities or
            # the Admin V2 diagnostics panel must not open a reserve under a stale or empty key.
            # That state would spend a slot of the bounded registry -- evicting a real film's
            # hold -- and charge ``reserve_budget`` with a window no viewer ever reads.
            plan = desired
        desired_reason = plan.desired_reason or plan.reason
        snap = gov_snap or {}
        if desired_reason == "memory_pressure":
            profile = "low_memory"
            min_ms, max_ms, rebuf_ms = 5_000, 15_000, 2_500
        elif plan.buffer_seconds >= 30.0:
            profile = "large"
            min_ms, max_ms, rebuf_ms = 12_000, 60_000, 3_500
        elif plan.buffer_seconds <= 12.0:
            profile = "fast_start"
            min_ms, max_ms, rebuf_ms = 3_000, 20_000, 1_200
        else:
            profile = "standard"
            min_ms, max_ms, rebuf_ms = 6_000, 40_000, 2_000
        return {
            "recommended_profile": profile,
            "target_buffer_seconds": plan.buffer_seconds,
            "min_buffer_ms": min_ms,
            "max_buffer_ms": max_ms,
            "rebuffer_ms": rebuf_ms,
            "parallel_downloads": plan.stream_workers,
            "reason": plan.reason,
            "memory_pressure": snap.get("memory_utilization"),
            "ewma_throughput_mbps": (
                round(self._ewma_throughput_bps / 1_000_000.0, 2)
                if self._ewma_throughput_bps is not None else None
            ),
            "cancelled_post_seek_jobs": self._cancelled_post_seek_jobs,
            "cancelled_post_seek_bytes": self._cancelled_post_seek_bytes,
            # Additive since 0.8.23: what the instantaneous signals asked for, whether the
            # committed reserve is still waiting on dwell, and non-seek cancel bytes.
            "desired_buffer_seconds": desired.buffer_seconds,
            "reserve_held": plan.reason.endswith("+held"),
            "reserve_transitions": self._reserve.transitions,
            "reserve_for_active_item": watching,
            "abandoned_cancel_bytes": self._abandoned_cancel_bytes,
            # Additive since 0.8.25: whose film the numbers describe.  Only a bound answer
            # names one, and it only ever names the asking session's own stream, so a
            # fallback reply cannot tell a caller what somebody else is streaming.
            "advice_scope": scope,
            "advice_bound": bound,
            "advice_item_id": (key if bound else None),
            # Additive since 0.8.25: how much of "the current film" the process reserve can
            # claim, and the committed state behind it, so a pilot can see churn instead of
            # guessing.  Separate words for a separate question -- see ``_reserve_scope``.
            "reserve_scope": reserve_scope,
            "reserve_live_items": live_items,
            "reserve_item_diagnostics": self._reserve.diagnostics(key),
            "reserve_budget": self._reserve_budget(),
        }

    def _reserve_budget(self) -> Dict[str, Any]:
        """RAM cost of the committed reserve, summed over files and in the pilot's own units.

        ``reserve_item_diagnostics`` describes one film; the hold is per film, so an operator
        weighing the switch against the ring buffer needs the total.  Bytes, not guesses: the
        ceiling is the same number ``committed_stream_buffer_plan`` is clamped to.
        """
        block = max(1, int(self.block_size))
        summary = self._reserve.aggregate()
        ceiling = self._reserve_ceiling_blocks()
        mib = block / 1048576.0
        return {
            "enabled": summary["enabled"],
            "retire_dwell_seconds": summary["retire_dwell_seconds"],
            "dead_band_seconds": summary["dead_band_seconds"],
            "max_keys": summary["max_keys"],
            "tracked_keys": summary["tracked_keys"],
            "committed_blocks": summary["committed_blocks"],
            "committed_mib": round(summary["committed_blocks"] * mib, 2),
            "deepest_file_blocks": summary["deepest_file_blocks"],
            "deepest_file_mib": round(summary["deepest_file_blocks"] * mib, 2),
            "per_file_ceiling_blocks": ceiling,
            "per_file_ceiling_mib": round(ceiling * mib, 2),
            "block_bytes": block,
            "cache_budget_bytes": int(self.max_cache_bytes),
            "reserved_inflight_bytes": int(self._reserved_inflight_bytes),
            "holds": summary["holds"],
            "transitions": summary["transitions"],
        }

    def _cancel_superseded_session_locked(
        self,
        key: str,
        playback_session_id: str,
        keep_start_blk: int,
        keep_end_blk: int,
    ) -> int:
        live = self._session_streams.get((key, playback_session_id))
        if not live:
            return 0
        cancelled = 0
        for token, (old_jobs, old_start, old_end) in list(live.items()):
            # If the new request is inside or right at the edge of this window, keep
            # its prefetches warm.
            if not (keep_start_blk >= old_start and keep_start_blk <= old_end + 1):
                cancelled += self._retire_session_window_locked(
                    token, old_jobs, keep_start_blk, keep_end_blk,
                )
        if cancelled:
            self._cancelled_post_seek_jobs += cancelled
        return cancelled

    def _retire_session_window_locked(
        self,
        token: "_Consumer",
        old_jobs: Dict[Tuple[str, int], _Job],
        keep_start_blk: int,
        keep_end_blk: int,
    ) -> int:
        # The session no longer wants this window: tell that reader so it stops
        # pulling blocks for it. Cancelling in-flight jobs alone is not enough — a
        # reader parked at a yield has nothing in flight to cancel and re-registers
        # the whole window on its next block.
        token.superseded = True
        cancelled = 0
        for job_map_key, job in list(old_jobs.items()):
            if keep_start_blk <= job.block_index <= keep_end_blk:
                continue
            had_consumers = bool(job.consumers)
            self._release_consumer_locked(job, token, reason="seek")
            old_jobs.pop(job_map_key, None)
            if had_consumers and len(job.consumers) == 0:
                cancelled += 1
        return cancelled

    async def _superseded_reader_stopped(
        self,
        consumer: "_Consumer",
        key: str,
        cur_blk: int,
        background: bool,
        playback_session_id: Optional[str],
    ) -> bool:
        """True when a superseded reader must stop fetching its abandoned window.

        Blocks already resident in the cache cost the provider nothing, so the
        reader keeps delivering them; it stops at the first block that would need
        a fetch. The block being served is never interrupted and other sessions'
        or accounts' jobs are untouched.
        """
        if not consumer.superseded or background or not playback_session_id:
            return False
        async with self._lock:
            return not self._block_is_resident_locked(key, cur_blk, time.monotonic())

    def _block_is_resident_locked(self, key: str, cur_blk: int, now: float) -> bool:
        """True when serving this block costs the provider nothing."""
        entry = self._cache.get((key, cur_blk))
        return entry is not None and entry.expires_at > now

    def _store_fetched_block_locked(self, job: _Job, data: bytes, start_time: float) -> None:
        self._record_block_rate_locked(
            job.cache_key, len(data), time.monotonic() - start_time, job.block_index,
        )
        cache_key = (job.cache_key, job.block_index)
        now = time.monotonic()
        expires_at = now + self.cache_ttl_seconds
        existing = self._cache.get(cache_key)

        if existing is not None:
            # Account-specific job completed a block already verified and cached.
            # Preserve existing canonical bytes, add demand pins for awaiting readers,
            # and refresh TTL without double-counting RAM budget.
            existing.pinned_count += len(job.demand_consumers)
            existing.expires_at = max(existing.expires_at, expires_at)
            # The provider paid for this block again, so it is no longer a reuse
            # candidate for readers that only now start asking for it.
            existing.stored_at = now
            job.pin_owned = set(job.demand_consumers)
            self._cache.move_to_end(cache_key)
        else:
            actual_size = len(data)
            entry = _CacheEntry(
                data=data,
                expires_at=expires_at,
                role=job.metrics_role,
                stored_at=now,
            )
            # Pinned for all awaiting demand readers so other workers cannot evict
            entry.pinned_count = len(job.demand_consumers)
            job.pin_owned = set(job.demand_consumers)
            self._cache[cache_key] = entry
            self._current_cache_bytes += actual_size
            get_transfer_metrics().add_block_completed(actual_size, entry.role)
            self.on_block_fetched(
                job.cache_key,
                job.block_index,
                actual_size,
                now - start_time,
            )

        job.stored_at = now

        if not job.future.done():
            # Signal only; the bytes live exclusively in the cache
            # entry (pinned for demand readers above).
            job.future.set_result(None)

    def _fail_job_locked(self, job: _Job, exc: Optional[BaseException]) -> None:
        if not job.future.done():
            if isinstance(exc, asyncio.CancelledError):
                job.future.cancel()
            else:
                job.future.set_exception(
                    exc or RuntimeError("Block fetch failed")
                )

    async def _register_active_stream(
        self,
        key: str,
        effective_job_key: str,
        plan: StreamBufferPlan,
        consumer_token: object,
        registered_jobs: Dict[Tuple[str, int], _Job],
        start_block: int,
        last_block: int,
        background: bool,
        playback_session_id: Optional[str],
    ) -> None:
        window_end = min(last_block, start_block + plan.read_ahead_blocks)
        if not background:
            consumer_token.block_index = start_block
        async with self._lock:
            self._active_streams_by_key[effective_job_key] += 1
            self._key_worker_limits[effective_job_key] = plan.stream_workers
            if not background:
                self._note_viewing_locked(key)
            if playback_session_id and not background:
                self._cancel_superseded_session_locked(
                    key, playback_session_id, start_block, window_end
                )
                # The new window is recorded after the supersession pass, so a reader
                # never retires itself; the token keeps it addressable while other
                # readers of the same session continue.
                # Recorded under the same lock as the window itself, so the film a session
                # is on is server evidence and never only whatever the client last said.
                self._note_session_item_locked(playback_session_id, key)
                self._session_streams.setdefault((key, playback_session_id), {})[
                    consumer_token
                ] = (registered_jobs, start_block, window_end)

    def _note_viewing_locked(self, key: str) -> None:
        self._viewing_streams[key] = self._viewing_streams.get(key, 0) + 1
        self._viewing_streams.move_to_end(key)
        while len(self._viewing_streams) > 128:
            self._viewing_streams.popitem(last=False)

    def _forget_viewing_locked(self, key: str) -> None:
        remaining = self._viewing_streams.get(key, 1) - 1
        if remaining <= 0:
            self._viewing_streams.pop(key, None)
        else:
            self._viewing_streams[key] = remaining

    async def _unregister_active_stream(
        self,
        key: str,
        effective_job_key: str,
        consumer_token: object,
        background: bool,
        playback_session_id: Optional[str],
    ) -> None:
        async with self._lock:
            if not background:
                self._forget_viewing_locked(key)
            if playback_session_id and not background:
                live = self._session_streams.get((key, playback_session_id))
                if live is not None:
                    # Only this reader's record goes: a sibling Range request of the
                    # same session stays supersession-addressable.
                    live.pop(consumer_token, None)
                    if not live:
                        self._session_streams.pop((key, playback_session_id), None)
            remaining = self._active_streams_by_key.get(effective_job_key, 1) - 1
            if remaining <= 0:
                self._active_streams_by_key.pop(effective_job_key, None)
                self._key_worker_limits.pop(effective_job_key, None)
            else:
                self._active_streams_by_key[effective_job_key] = remaining

    async def _maybe_refresh_adaptive_plan(
        self,
        key: str,
        effective_job_key: str,
        bitrate_bps: Optional[int],
        background: bool,
        cur_blk: int,
        consumer_token: object,
    ) -> int:
        # A refresh is a demand like any other, and it is the one demand in the life of a reader that
        # never passed through :meth:`_viewer_stream_buffer_plan`.  Without this the reader that
        # travels far enough -- a scrub the player issued without reopening a window, a second
        # account pulling the head of the film the first one is watching -- moves the anchor of a
        # series it never measured and has its bytes booked into it.
        # A reader whose window was superseded is draining the position the session left, and a
        # technical reader never held one: both keep their bytes, neither gets to say where the film
        # is being watched.
        tracks = (not background and getattr(consumer_token, "tracks", True)
                  and not getattr(consumer_token, "superseded", False))
        if tracks:
            self.note_position_change(key, cur_blk, travel=_PLAN_REFRESH_STRIDE_BLOCKS)
        plan = self.committed_stream_buffer_plan(
            key=key, bitrate_bps=bitrate_bps, background=background,
            position_block=cur_blk if tracks else None,
        )
        if tracks:
            # The reader has travelled since the window opened, and the place it is drinking from
            # now is the one the next demand has to leave behind to count as a seek.
            consumer_token.block_index = cur_blk
            self._note_position_window(key, cur_blk, plan.read_ahead_blocks)
        async with self._lock:
            self._key_worker_limits[effective_job_key] = plan.stream_workers
        return plan.read_ahead_blocks

    async def _unpin_safe(self, entry: Optional[_CacheEntry]) -> None:
        if entry is not None:
            await self._unpin(entry)

    def _slice_block_chunk(
        self, entry: _CacheEntry, cur_blk: int, start_offset: int, end_offset: int
    ) -> bytes:
        blk_start = cur_blk * self.block_size
        s_start = max(0, start_offset - blk_start)
        s_end = min(len(entry.data), end_offset - blk_start)
        return entry.data[s_start:s_end]

    async def stream(
        self,
        key: str,
        offset: int,
        length: Optional[int],
        total: int,
        fetch: Callable[[int, int], Awaitable[bytes]],
        job_key: Optional[str] = None,
        account_id: Optional[str] = None,
        background: bool = False,
        bitrate_bps: Optional[int] = None,
        playback_session_id: Optional[str] = None,
        track_position: bool = True,
    ) -> AsyncIterator[bytes]:
        """Stream byte range with adaptive parallel fetching and prefetching.

        ``track_position=False`` is for a read that fetches bytes *about* the file rather than the
        bytes a viewer is watching -- it takes a plan sized without a position claim and leaves the
        position generation of the key alone.  Callers of that kind are the MP4 view's head block and
        tail-index pump (``playback_view._head_stream_kwargs``), which read the stored key while a
        viewer of the same key is streaming from somewhere else.
        """
        if self._closed:
            raise RuntimeError("ParallelTelegramStreamManager is closed")
        _validate_stream_request(key, offset, length, total)
        if offset >= total or length == 0:
            return

        effective_account_id, effective_job_key = _stream_identity(
            key, job_key, account_id)

        start_offset = offset
        end_offset = total if length is None else min(total, offset + length)
        if start_offset >= end_offset:
            return

        B = self.block_size
        start_block = start_offset // B
        last_block = (end_offset - 1) // B
        gov_snap = self._governor_snapshot_safe()
        plan = self._viewer_stream_buffer_plan(
            key, bitrate_bps, background, gov_snap, start_block, track_position,
        )
        read_ahead_blocks = plan.read_ahead_blocks

        consumer_token = _Consumer(playback_session_id, track_position)
        registered_jobs: Dict[Tuple[str, int], _Job] = {}
        current_pinned: Optional[_CacheEntry] = None
        idle = _IdleTracker(get_transfer_metrics(), background)
        # Reference point for reuse accounting: what was already resident when this
        # reader started is reuse, what it caused to be fetched is not.
        opened_at = time.monotonic()

        await self._register_active_stream(
            key, effective_job_key, plan, consumer_token, registered_jobs,
            start_block, last_block, background, playback_session_id,
        )

        try:
            for cur_blk in range(start_block, last_block + 1):
                if self._closed:
                    raise RuntimeError("ParallelTelegramStreamManager is closed")

                if await self._superseded_reader_stopped(
                    consumer_token, key, cur_blk, background, playback_session_id,
                ):
                    return

                if cur_blk > start_block and cur_blk % _PLAN_REFRESH_STRIDE_BLOCKS == 0:
                    read_ahead_blocks = await self._maybe_refresh_adaptive_plan(
                        key, effective_job_key, bitrate_bps, background, cur_blk, consumer_token,
                    )

                # SEEK79 B3: mark demand_in_flight before acquiring the block.
                # Bytes fetched during acquisition are demand-driven, not idle.
                idle.note_fetch_start()
                try:
                    entry, job, from_cache, owns_pin = await self._acquire_block(
                        key, effective_job_key, cur_blk, total, fetch, consumer_token,
                        registered_jobs, last_block, read_ahead_blocks,
                        account_id=effective_account_id, background=background,
                    )
                except _SupersededWindowStopped:
                    return
                # Only the owner unpins.  Serving an entry this reader never pinned
                # (a prefetched block) must not spend another reader's reference.
                current_pinned = entry if owns_pin else None

                # The reader now holds the entry (and, if it owns one, the pin), so the
                # job stops tracking it. Extracted to keep ``stream`` within C901.
                async with self._lock:
                    self._retire_served_job_locked(
                        job, consumer_token, registered_jobs, (effective_job_key, cur_blk),
                    )

                # Slice chunk
                chunk = self._slice_block_chunk(entry, cur_blk, start_offset, end_offset)

                try:
                    if chunk:
                        self._record_served_chunk(
                            entry, chunk, from_cache, background, opened_at,
                        )
                        self._book_shared_serve(
                            job, consumer_token, from_cache,
                            _task_signature(effective_account_id, job_key, background,
                                            playback_session_id),
                        )
                        idle.note_yield()
                        yield chunk
                finally:
                    # On resume from yield release previous pin BEFORE acquiring next block
                    await self._unpin_safe(current_pinned)
                    current_pinned = None

        finally:
            idle.close()
            await self._unpin_safe(current_pinned)
            current_pinned = None

            await self._unregister_active_stream(
                key, effective_job_key, consumer_token, background, playback_session_id
            )

            await self._release_registered_jobs(registered_jobs, consumer_token)

    def _retire_dead_attempt_locked(
        self,
        job: _Job,
        consumer_token: object,
        registered_jobs: Dict[Tuple[str, int], _Job],
    ) -> None:
        """Drop this reader from an attempt that died before delivering anything.

        ``_retire_served_job_locked`` keys the unregistration off the block being
        served, which is right for a delivery and wrong for a death: the attempt can be
        registered under more than one key (the block it was demanded for and the
        read-ahead it was scheduled from), and a death leaves none of them with a future
        reader.  A token left in ``consumers`` of a cancelled attempt keeps the
        last-consumer guard false forever, so the block nobody will ever read again
        still looks wanted.
        """
        for map_key, registered in list(registered_jobs.items()):
            if registered is job:
                registered_jobs.pop(map_key, None)
        self._release_consumer_locked(job, consumer_token, reason="teardown")

    def _retire_served_job_locked(
        self,
        job: Optional[_Job],
        consumer_token: object,
        registered_jobs: Dict[Tuple[str, int], _Job],
        job_map_key: Tuple[str, int],
    ) -> None:
        """Stop tracking a reader that has taken delivery of its block."""
        if job is not None:
            job.consumers.discard(consumer_token)
            job.demand_consumers.discard(consumer_token)
        registered_jobs.pop(job_map_key, None)

    @staticmethod
    def _record_served_chunk(
        entry: _CacheEntry, chunk: bytes, from_cache: bool, background: bool,
        opened_at: float,
    ) -> None:
        """Record client/cache-hit bytes for a served chunk.

        Extracted from ``stream`` to keep its cyclomatic complexity within the
        lint limit. Cache-hit bytes count only actually-served bytes (not the
        full block size) so the documented invariant
        ``cache_hit_bytes ⊆ client_bytes`` holds even for partial-range reads.

        ``from_cache`` alone cannot separate the two ways a resident block is
        reached: bytes the provider delivered for *this* stream's own read-ahead
        cost a full fetch and must not be reported as reuse, while bytes already
        resident when the stream opened cost nothing. ``stored_at`` vs
        ``opened_at`` makes that call; a reader that joined another reader's
        in-flight fetch is in neither bucket (``provider_payload < client`` shows
        that saving).
        """
        entry.served = True
        role = "background" if background else "playback"
        metrics = get_transfer_metrics()
        metrics.add_client_bytes(len(chunk), role)
        if not from_cache:
            return
        if entry.stored_at < opened_at:
            metrics.add_cache_hit_bytes(len(chunk), role)
        else:
            metrics.add_read_ahead_served_bytes(len(chunk), role)

    def _book_shared_serve(
        self,
        job: Optional[_Job],
        consumer_token: object,
        from_cache: bool,
        signature: Tuple[str, str, Optional[str], Optional[str]],
    ) -> None:
        """Book the one saving a shared fetch provably made: a delivered block.

        A trip pays for one block, so the first reader it serves absorbs that block
        and every further reader of the same trip is one request that never happened.
        Booking on delivery rather than on the join is what keeps the ledger honest
        about the cases a join cannot distinguish: a fetch that then failed, one
        everybody abandoned, a read-ahead block nobody reached, and the eviction-retry
        loop that passes a reader over the same job twice all deliver nothing, so they
        book nothing. A cancelled owner is the subtle one: two readers left served by
        the owner's paid trip save one block, not two, because the surviving first
        serve absorbs it.

        ``shared_fetch_cross_task_bytes`` narrows that total to the joins the manager
        can prove were a *different task* than the serve the trip paid for: another
        transfer role, another ``job_key``, or two known playback sessions. Equal
        ``job_key == account_id`` with no session on either side is real sharing but
        unprovable attribution, so it stays out of the cross-task figure, which the
        report must then read as "not measured" and never as zero.

        Runs once per delivered block per reader (no allocation on the hit path), off
        the chunk loop, and takes no lock beyond the metrics lock the counter needs.
        """
        if job is None or (from_cache and job.stored_at is None):
            return
        served = job.shared_served
        if consumer_token in served:
            return
        served.add(consumer_token)
        paid = job.shared_paid
        if paid is None:
            job.shared_paid = signature
            return
        _, paid_role, paid_job_key, paid_session = paid
        _, role, job_key, session = signature
        get_transfer_metrics().add_shared_fetch(
            job.length,
            cross_task=(paid_role != role or paid_job_key != job_key
                        or bool(paid_session and session and paid_session != session)),
            role=role,
        )

    async def _unpin(self, entry: _CacheEntry) -> None:
        async with self._lock:
            # Ownership in _acquire_block/_release_consumer_locked keeps this count
            # exact; the clamp only stops a missed release from leaving an entry the
            # reader still serves permanently unevictable.
            if entry.pinned_count > 0:
                entry.pinned_count -= 1
            self._mem_cond.notify_all()

    async def _acquire_block(  # noqa: C901 - demand/wait branches
        self,
        key: str,
        job_key: str,
        cur_blk: int,
        total: int,
        fetch: Callable[[int, int], Awaitable[bytes]],
        consumer_token: object,
        registered_jobs: Dict[Tuple[str, int], _Job],
        last_block: int,
        read_ahead_blocks: int,
        account_id: Optional[str] = None,
        background: bool = False,
    ) -> Tuple[_CacheEntry, Optional[_Job], bool, bool]:
        """Pin the cache entry for one block, waiting for its fetch if needed.

        Returns ``(entry, job, from_cache, owns_pin)``. ``from_cache`` is True when
        the entry was found already cached by ``_attach_cached_locked`` on any retry
        iteration (i.e. no provider fetch was needed for this reader). ``owns_pin``
        says whether this reader holds the entry's one reference: a pin granted by a
        completed job and claimed on resume belongs to the claimer, never to both.
        """
        cache_key = (key, cur_blk)
        entry: Optional[_CacheEntry] = None
        job: Optional[_Job] = None
        from_cache: bool = False
        owns_pin: bool = False
        _acquire_attempts = 0

        # Retry if a prefetch entry was evicted before we pinned it:
        # re-acquiring attaches demand (or creates a fresh demand job
        # pinned at completion), so the second pass is guaranteed.
        acquire_started = time.monotonic()
        while entry is None:
            _acquire_attempts += 1
            if _acquire_attempts > 50:
                raise RuntimeError(
                    f"Failed to pin block {cur_blk} for key {key!r} after 50 attempts "
                    "(persistent eviction pressure or logic error)"
                )
            async with self._lock:
                now = time.monotonic()
                # 1. Early demand block scheduling MUST precede prefetch start
                entry = self._attach_cached_locked(
                    key, cache_key, cur_blk, now, background=background,
                    superseded=bool(getattr(consumer_token, "superseded", False)),
                )
                if entry is not None:
                    from_cache = True
                    owns_pin = True
                    # A read-ahead join whose block landed before the demand pass still
                    # belongs to that trip; stored_at rejects ordinary cache hits and a
                    # block replaced by another fetch.
                    joined = registered_jobs.get((job_key, cur_blk))
                    if joined is not None:
                        if (joined.stored_at == entry.stored_at
                                and joined.future.done()
                                and not joined.future.cancelled()
                                and joined.future.exception() is None):
                            job = joined
                        else:
                            # Cache was satisfied by a different fetch (e.g., another
                            # account): drop this reader from the stale registered job
                            # so closing/seeking does not orphan its consumer token.
                            self._retire_dead_attempt_locked(
                                joined, consumer_token, registered_jobs,
                            )
                else:
                    if not background and getattr(consumer_token, "superseded", False):
                        raise _SupersededWindowStopped
                    job = self._attach_demand_locked(
                        key, job_key, cur_blk, total, fetch, consumer_token, registered_jobs,
                        account_id=account_id, background=background,
                    )

                # 2. Prefetch blocks ahead within window
                self._schedule_prefetch_locked(
                    key, job_key, cur_blk, last_block, read_ahead_blocks, total, fetch,
                    consumer_token, registered_jobs, now, account_id=account_id,
                    background=background,
                )

                self._maybe_start_workers()

            # Await job completion if not cached. The future is a
            # readiness signal only; bytes are read from the pinned
            # cache entry (demand completions pin for their readers,
            # so the entry cannot be evicted under us).
            if entry is None:
                if job is None:
                    raise RuntimeError(f"Failed to acquire block {cur_blk} for key {key}")
                # Bounded: a job that is queued behind stalled workers, or whose
                # provider await never returns, must end the response instead of
                # holding this reader with no progress and no deadline.
                remaining = self.demand_wait_deadline_seconds - (time.monotonic() - acquire_started)
                if remaining <= 0:
                    raise asyncio.TimeoutError(
                        f"No progress on block {cur_blk} for {key!r} within "
                        f"{self.demand_wait_deadline_seconds}s"
                    )
                try:
                    await self._await_job_readiness(job, consumer_token, remaining,
                                                    background)
                except _AttemptDied:
                    # Nobody's fault but the attempt's: the loop attaches demand again
                    # and the block is fetched once more, on a live trip this time.
                    # The retry only has a future if there is something to retry into:
                    # a manager that closed mid-wait cancelled this attempt precisely
                    # because it will never serve again, so re-attaching would demand a
                    # block no worker will ever start and hold the response for the whole
                    # demand deadline instead of ending it here.
                    async with self._lock:
                        self._retire_dead_attempt_locked(job, consumer_token,
                                                         registered_jobs)
                    if self._closed:
                        raise RuntimeError(
                            "ParallelTelegramStreamManager is closed") from None
                    continue
                except asyncio.TimeoutError:
                    if job.future.done() and (
                        job.future.cancelled() or job.future.exception() is not None
                    ):
                        # The job reported its own failure (a block fetch timeout
                        # looks the same from here). That is an outcome, not a
                        # reason to start waiting again.
                        raise
                    # Only the wait expired: the job is still queued. The shield
                    # keeps it alive for other readers, and the deadline bounds us.
                    continue

                async with self._lock:
                    entry = self._cache.get(cache_key)
                    if entry is not None:
                        self._cache.move_to_end(cache_key)
                        owns_pin = consumer_token in job.pin_owned
                        job.pin_owned.discard(consumer_token)
                    # else: evicted before pinning; loop re-acquires.

        return entry, job, from_cache, owns_pin

    @staticmethod
    async def _await_job_readiness(
        job: _Job, consumer_token: object, remaining: float, background: bool
    ) -> None:
        """Wait for one attempt, keeping a cancellation it ordered away from the reader.

        ``shield`` is what lets several readers share one trip, so the CancelledError
        that reaches here is either ours (the client went away, and that must stand) or
        the attempt's own death.  The second is an outcome for this block, never a reason
        to kill a response: a window its session left behind stops quietly, and anything
        still wanted is demanded again.
        """
        task = asyncio.current_task()
        requested = task.cancelling() if task is not None else 0
        try:
            await asyncio.wait_for(asyncio.shield(job.future), timeout=remaining)
        except asyncio.CancelledError:
            if (task is not None and task.cancelling() > requested) \
                    or not job.future.cancelled():
                raise
            if not background and getattr(consumer_token, "superseded", False):
                raise _SupersededWindowStopped from None
            raise _AttemptDied from None

    def _attach_cached_locked(
        self, key: str, cache_key: Tuple[str, int], cur_blk: int, now: float,
        background: bool = False, superseded: bool = False,
    ) -> Optional[_CacheEntry]:
        """Pin a live cache entry for the reader. Returns None on a miss.

        Cache-hit bytes are counted at serve time in ``stream`` (actual bytes
        yielded), not here at attach time (full block size). Counting the full
        block here would break the documented invariant
        ``cache_hit_bytes ⊆ client_bytes`` for partial-range reads.
        """
        e = self._cache.get(cache_key)
        if e is not None and e.expires_at > now:
            self._cache.move_to_end(cache_key)
            if not background and not superseded:
                # The TTL documents an *idle* chunk: anchoring it at the fetch made a
                # rewind later than the TTL re-pay the provider for bytes we had.
                e.expires_at = now + self.cache_ttl_seconds
            e.pinned_count += 1
            self.on_cache_hit(key, cur_blk)
            return e
        return None

    @staticmethod
    def _name_job_session(job: _Job, consumer_token: object) -> None:
        """Which playback session opened this block, for whoever later abandons it.

        The viewer that opened a shared block owns its abandoned transfer: a second
        session joining a fetch already on its way reads bytes paid for once, so
        booking them a second time would invent traffic nobody transferred.
        """
        if job.session_id is None:
            job.session_id = getattr(consumer_token, "session_id", None)

    def _attach_demand_locked(
        self,
        key: str,
        job_key: str,
        cur_blk: int,
        total: int,
        fetch: Callable[[int, int], Awaitable[bytes]],
        consumer_token: object,
        registered_jobs: Dict[Tuple[str, int], _Job],
        account_id: Optional[str] = None,
        background: bool = False,
    ) -> _Job:
        """Attach the reader to an existing job or create a demand job for the block."""
        job_map_key = (job_key, cur_blk)
        self.on_cache_miss(key, cur_blk)
        blk_off = cur_blk * self.block_size
        blk_len = min(self.block_size, total - blk_off)
        job = self._deliverable_attempt_locked(job_map_key) or self._shared_fetch_locked(
            job_key, cur_blk, key, account_id, blk_len)
        if job is not None:
            job.consumers.add(consumer_token)
            job.demand_consumers.add(consumer_token)
            # A demand pin revives a block whose earlier reader walked away; the
            # abandonment flag only stops a resume while nobody wants the block.
            job.abandoned = False
            registered_jobs[job_map_key] = job
            self._name_job_session(job, consumer_token)
            if not background:
                # A viewer needs this exact block now, even if background work
                # started fetching it first: promote the shared job to viewer
                # demand so it is no longer counted/preempted as background.
                job.background = False
                job.priority = 0
            elif job.background and job.priority > 2:
                job.priority = 2
        else:
            job = _Job(
                job_key, cur_blk, blk_off, blk_len, fetch, priority=0,
                cache_key=key, account_id=account_id, background=background,
            )
            job.consumers.add(consumer_token)
            job.demand_consumers.add(consumer_token)
            self._jobs[job_map_key] = job
            if account_id:
                self._fetches_by_block[(account_id, key, cur_blk)] = job
            registered_jobs[job_map_key] = job
            self._name_job_session(job, consumer_token)
        return job

    def _schedule_prefetch_locked(
        self,
        key: str,
        job_key: str,
        cur_blk: int,
        last_block: int,
        read_ahead_blocks: int,
        total: int,
        fetch: Callable[[int, int], Awaitable[bytes]],
        consumer_token: object,
        registered_jobs: Dict[Tuple[str, int], _Job],
        now: float,
        account_id: Optional[str] = None,
        background: bool = False,
    ) -> None:
        # A superseded reader must not extend the window its session left behind.
        # Blocks already resident are still served for free; nothing new is asked
        # of the provider, so the stale pipeline drains instead of self-refilling.
        # getattr keeps foreign tokens (unit-test doubles pass a bare object) inert.
        if getattr(consumer_token, "superseded", False):
            return
        prefetch_end = min(last_block + 1, cur_blk + 1 + read_ahead_blocks)
        for ahead_blk in range(cur_blk + 1, prefetch_end):
            self._schedule_prefetch_block_locked(
                key, job_key, ahead_blk, total, fetch, consumer_token, registered_jobs, now,
                account_id=account_id, background=background,
            )

    def _schedule_prefetch_block_locked(
        self,
        key: str,
        job_key: str,
        ahead_blk: int,
        total: int,
        fetch: Callable[[int, int], Awaitable[bytes]],
        consumer_token: object,
        registered_jobs: Dict[Tuple[str, int], _Job],
        now: float,
        account_id: Optional[str] = None,
        background: bool = False,
    ) -> None:
        ahead_key = (key, ahead_blk)
        cached_entry = self._cache.get(ahead_key)
        if cached_entry is not None and cached_entry.expires_at > now:
            return

        blk_off = ahead_blk * self.block_size
        blk_len = min(self.block_size, total - blk_off)
        if blk_len <= 0:
            return

        ahead_job_key = (job_key, ahead_blk)
        existing_job = self._deliverable_attempt_locked(ahead_job_key) \
            or self._shared_fetch_locked(job_key, ahead_blk, key, account_id, blk_len)
        if existing_job is not None:
            # Nothing is booked here: an ahead block this reader never reaches can be
            # retired before it fetches (a seek drops five such attempts), and a block
            # it does reach is booked at delivery by ``_book_shared_serve`` -- which is
            # also what makes a join first made in read-ahead count once, when the
            # demand pass later finds the same trip already serving it.
            existing_job.consumers.add(consumer_token)
            registered_jobs[ahead_job_key] = existing_job
            self._name_job_session(existing_job, consumer_token)
        else:
            new_job = _Job(
                job_key, ahead_blk, blk_off, blk_len, fetch, priority=1,
                cache_key=key, account_id=account_id, background=background,
            )
            new_job.consumers.add(consumer_token)
            self._jobs[ahead_job_key] = new_job
            if account_id:
                self._fetches_by_block[(account_id, key, ahead_blk)] = new_job
            registered_jobs[ahead_job_key] = new_job
            self._name_job_session(new_job, consumer_token)
            self.on_prefetch_scheduled(key, ahead_blk)

    async def _release_registered_jobs(
        self,
        registered_jobs: Dict[Tuple[str, int], _Job],
        consumer_token: object,
    ) -> None:
        async with self._lock:
            for j in list(registered_jobs.values()):
                self._release_consumer_locked(j, consumer_token, reason="teardown")
            registered_jobs.clear()
            self._mem_cond.notify_all()
            self._maybe_start_workers()

    def _release_consumer_locked(
        self, j: _Job, consumer_token: object, *, reason: Optional[str] = None
    ) -> None:
        # Ownership, not demand membership: only a reader the completion actually
        # pinned may return that pin, so releasing one superseded reader can never
        # make the entry another reader is serving evictable.
        owned = consumer_token in j.pin_owned
        j.consumers.discard(consumer_token)
        j.demand_consumers.discard(consumer_token)
        j.pin_owned.discard(consumer_token)
        if owned and j.future.done() and not j.future.cancelled() and j.future.exception() is None:
            cached = self._cache.get((j.cache_key, j.block_index))
            if cached is not None and cached.pinned_count > 0:
                cached.pinned_count -= 1

        if len(j.consumers) == 0:
            # Stamped before the branch below, so a read that is no longer reachable
            # through ``fetch_task`` -- abandoned by a timeout, still dying -- keeps the
            # cause that retired it instead of losing it.
            self._note_cancel_cause(j, reason or "teardown")
            if not j.started:
                self._forget_job_locked(j)
                if not j.future.done():
                    j.future.cancel()
            elif not j.future.done() and j.fetch_task and not j.fetch_task.done():
                # Reaching here means no other reader shares the block: a superseded
                # window never interrupts a concurrent viewer or background task.
                j.cancel_ordered = True
                j.fetch_task.cancel()
            # The cancel above can land on an attempt that already timed out, in which
            # case it changes nothing. ``abandoned`` is what actually stops a resume,
            # so a seek or client disconnect never pulls a block nobody will read.
            j.abandoned = True

    @staticmethod
    async def _wait_for_workers(tasks_to_wait: list[asyncio.Task]) -> None:
        if not tasks_to_wait:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks_to_wait, return_exceptions=True),
                timeout=5.0,
            )
            return
        except asyncio.TimeoutError:
            for t in tasks_to_wait:
                if not t.done():
                    t.cancel()
        # A provider await that ignores cancellation cannot be awaited to
        # completion. Shutdown reports it and moves on instead of hanging the
        # process (and every stream still referencing the manager) forever.
        _, pending = await asyncio.wait(tasks_to_wait, timeout=2.0)
        if pending:
            logger.warning(
                "%d stream worker(s) still running after cancellation; abandoning them "
                "to keep shutdown bounded", len(pending))

    async def close(self) -> None:
        """Close manager, cancelling in-flight work and clearing cache."""
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            for t in list(self._worker_tasks):
                t.cancel()
            for job in list(self._jobs.values()):
                if job.fetch_task and not job.fetch_task.done():
                    # A trip this manager killed is not resumable: without the mark a
                    # parked reader treats the cancellation as an attempt dying on its own
                    # and demands the block again, on a manager with no workers left.
                    job.cancel_ordered = True
                    job.fetch_task.cancel()
                if not job.future.done():
                    job.cancel_ordered = True
                    job.future.cancel()
            self._mem_cond.notify_all()
            tasks_to_wait = list(self._worker_tasks)

        await self._wait_for_workers(tasks_to_wait)

        async with self._lock:
            for job in list(self._jobs.values()):
                if not job.future.done():
                    job.cancel_ordered = True
                    job.future.cancel()
            self._jobs.clear()
            self._fetches_by_block.clear()
            # SEEK72 D5: count unserved cache entries as evicted_unused BEFORE
            # clearing, so close() doesn't silently drop unserved prefetched
            # blocks from the metrics balance.
            metrics = get_transfer_metrics()
            for entry in self._cache.values():
                if not entry.served:
                    metrics.add_evicted_unused(entry.size, entry.role)
            self._cache.clear()
            self._current_cache_bytes = 0
            self._reserved_inflight_bytes = 0
            self._viewing_streams.clear()
            self._key_bitrate_bps.clear()
            self._reserve.clear()
            self._running_jobs_by_key.clear()
            self._running_jobs_by_account.clear()
            self._active_workers = 0
            self._worker_tasks.clear()
            self._mem_cond.notify_all()

        self._record_close_metrics()

    def _record_close_metrics(self) -> None:
        """SEEK72 D6: emit close line respecting opt-out, unified JSON format.

        Extracted from ``close`` to keep its cyclomatic complexity within the
        lint limit. Respects TRANSFER_METRICS_LOG_ENABLED and uses the same
        JSON format as periodic lines (with "event":"close").
        """
        from resolver.transfer_metrics import transfer_log_enabled, _RUN_ID

        metrics = get_transfer_metrics()
        metrics.set_cache_resident_bytes(0)
        if not transfer_log_enabled():
            return
        try:
            from resolver.transfer_metrics import format_period_log_line

            record = metrics.period_log_record()
            record["event"] = "close"
            logger.info("transfer_metrics %s", format_period_log_line(record))
        except Exception:
            # SEEK75 R3: fallback must also be valid JSON (not a Python dict)
            # so log parsers never encounter a non-JSON line.
            import json as _json

            try:
                fallback = metrics.snapshot()
                fallback["event"] = "close"
                fallback["run_id"] = _RUN_ID
                logger.info(
                    "transfer_metrics %s",
                    _json.dumps(fallback, separators=(",", ":"), sort_keys=True, default=str),
                )
            except Exception:
                logger.warning("transfer_metrics close log failed")

    # Clear extension points for metrics
    def on_cache_hit(self, key: str, block_index: int) -> None:
        """Extension point for cache hits."""

    def on_cache_miss(self, key: str, block_index: int) -> None:
        """Extension point for cache misses."""

    def on_block_fetched(
        self, key: str, block_index: int, size: int, duration: float
    ) -> None:
        """Extension point when a block is fetched from upstream."""

    def on_prefetch_scheduled(self, key: str, block_index: int) -> None:
        """Extension point when prefetch is scheduled for a block."""

    def on_eviction(self, key: str, block_index: int, size: int) -> None:
        """Extension point when a block is evicted from cache."""
