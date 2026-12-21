"""Bounded parallel Telegram streaming manager.

Exports ParallelTelegramStreamManager providing bounded, fair, deduplicated,
and prefetching parallel block downloads with LRU caching and strict RAM bounds.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict
import logging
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
from resolver.transfer_metrics import begin_provider_attempt, end_provider_attempt, get_transfer_metrics

logger = logging.getLogger(__name__)


class _CacheEntry:
    __slots__ = ("data", "size", "expires_at", "pinned_count", "served", "role")

    def __init__(self, data: bytes, expires_at: float, role: str = "playback"):
        self.data: bytes = data
        self.size: int = len(data)
        self.expires_at: float = expires_at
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
        self.created_at: float = time.monotonic()
        # Readiness signal only: never holds block bytes, so completed jobs
        # retained in registered_jobs cannot keep evicted blocks alive.
        self.future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.future.add_done_callback(self._consume_future_exception)
        self.consumers: Set[object] = set()
        self.demand_consumers: Set[object] = set()
        self.fetch_task: Optional[asyncio.Task] = None
        self.reserved_bytes: int = 0
        self.started: bool = False
        self.account_id: Optional[str] = account_id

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


class ParallelTelegramStreamManager:
    """Bounded parallel streaming manager with LRU cache, prefetch, and fairness."""

    def __init__(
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
        self.resource_governor = resource_governor

        self._cache: OrderedDict[Tuple[str, int], _CacheEntry] = OrderedDict()
        self._current_cache_bytes: int = 0
        self._reserved_inflight_bytes: int = 0

        self._lock: asyncio.Lock = asyncio.Lock()
        self._mem_cond: asyncio.Condition = asyncio.Condition(self._lock)

        self._jobs: Dict[Tuple[str, int], _Job] = {}
        self._running_jobs_by_key: Dict[str, int] = defaultdict(int)
        self._running_jobs_by_account: Dict[str, int] = defaultdict(int)
        self._active_workers: int = 0
        self._worker_tasks: Set[asyncio.Task] = set()
        self._closed: bool = False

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
        return base

    def _background_running_locked(self) -> int:
        return sum(1 for j in self._jobs.values() if j.started and j.background)

    def _can_start_job_locked(self, j: _Job) -> bool:
        if self._running_jobs_by_key[j.key] >= self.workers:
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

    async def _execute_job(self, job: _Job) -> None:
        data: Optional[bytes] = None
        exc: Optional[BaseException] = None
        start_time = time.monotonic()
        timeout_seconds = self.download_timeout_seconds
        attempts = 1 + self.timeout_retries
        preempted = False
        metrics = get_transfer_metrics()
        role = job.metrics_role
        try:
            for attempt in range(1, attempts + 1):
                # Bind the attempt to this job's role for provider payload accounting.
                # begin/end wrap create_task so the fetch task shares the Attempt
                # holder by reference (context copy keeps the same object).
                attempt_token = begin_provider_attempt()
                with transfer_role(role):
                    fetch_task = asyncio.create_task(job.fetch_fn(job.offset, job.length))
                job.fetch_task = fetch_task
                try:
                    data = await asyncio.wait_for(fetch_task, timeout=timeout_seconds)
                    data = _validate_fetched_block(job, data)
                    end_provider_attempt(attempt_token)
                    exc = None
                    break
                except asyncio.TimeoutError:
                    exc = asyncio.TimeoutError(f"Block fetch timed out after {timeout_seconds}s")
                    metrics.add_provider_dropped(end_provider_attempt(attempt_token), role)
                    if attempt < attempts:
                        logger.warning(
                            "Block fetch for %s block %s timed out after %ss "
                            "(attempt %d/%d); retrying",
                            job.key, job.block_index, timeout_seconds, attempt, attempts,
                        )
                except asyncio.CancelledError:
                    metrics.add_provider_dropped(end_provider_attempt(attempt_token), role)
                    if job.preempted:
                        preempted = True
                    else:
                        exc = asyncio.CancelledError()
                    break
                except BaseException as e:
                    exc = e
                    metrics.add_provider_dropped(end_provider_attempt(attempt_token), role)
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
            self._jobs.pop((job.key, job.block_index), None)
            if not job.future.done():
                job.future.cancel()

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

        self._jobs.pop((job.key, job.block_index), None)

    def _store_fetched_block_locked(self, job: _Job, data: bytes, start_time: float) -> None:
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
            self._cache.move_to_end(cache_key)
        else:
            actual_size = len(data)
            entry = _CacheEntry(
                data=data,
                expires_at=expires_at,
                role=job.metrics_role,
            )
            # Pinned for all awaiting demand readers so other workers cannot evict
            entry.pinned_count = len(job.demand_consumers)
            self._cache[cache_key] = entry
            self._current_cache_bytes += actual_size
            get_transfer_metrics().add_block_completed(actual_size, entry.role)
            self.on_block_fetched(
                job.cache_key,
                job.block_index,
                actual_size,
                now - start_time,
            )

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
    ) -> AsyncIterator[bytes]:
        """Stream byte range with bounded parallel fetching and prefetching."""
        if self._closed:
            raise RuntimeError("ParallelTelegramStreamManager is closed")
        _validate_stream_request(key, offset, length, total)
        if offset >= total or length == 0:
            return

        effective_account_id = account_id or job_key
        effective_job_key = f"{key}::{job_key}" if job_key else key

        start_offset = offset
        end_offset = total if length is None else min(total, offset + length)
        if start_offset >= end_offset:
            return

        B = self.block_size
        start_block = start_offset // B
        last_block = (end_offset - 1) // B
        read_ahead_blocks = self.read_ahead_bytes // B

        consumer_token = object()
        registered_jobs: Dict[Tuple[str, int], _Job] = {}
        current_pinned: Optional[_CacheEntry] = None
        idle = _IdleTracker(get_transfer_metrics(), background)

        try:
            for cur_blk in range(start_block, last_block + 1):
                if self._closed:
                    raise RuntimeError("ParallelTelegramStreamManager is closed")

                # SEEK79 B3: mark demand_in_flight before acquiring the block.
                # Bytes fetched during acquisition are demand-driven, not idle.
                idle.note_fetch_start()
                entry, job, from_cache = await self._acquire_block(
                    key, effective_job_key, cur_blk, total, fetch, consumer_token, registered_jobs,
                    last_block, read_ahead_blocks, account_id=effective_account_id,
                    background=background,
                )
                current_pinned = entry

                # Remove completed registered jobs and consumer tokens to avoid retaining entire movie
                async with self._lock:
                    if job is not None:
                        job.consumers.discard(consumer_token)
                        job.demand_consumers.discard(consumer_token)
                    registered_jobs.pop((effective_job_key, cur_blk), None)

                # Slice chunk
                blk_start = cur_blk * B
                s_start = max(0, start_offset - blk_start)
                s_end = min(len(entry.data), end_offset - blk_start)
                chunk = entry.data[s_start:s_end]

                try:
                    if chunk:
                        self._record_served_chunk(entry, chunk, from_cache, background)
                        idle.note_yield()
                        yield chunk
                finally:
                    # On resume from yield release previous pin BEFORE acquiring next block
                    if current_pinned is not None:
                        await self._unpin(current_pinned)
                        current_pinned = None

        finally:
            idle.close()
            if current_pinned is not None:
                await self._unpin(current_pinned)
                current_pinned = None

            await self._release_registered_jobs(registered_jobs, consumer_token)

    @staticmethod
    def _record_served_chunk(
        entry: _CacheEntry, chunk: bytes, from_cache: bool, background: bool
    ) -> None:
        """Record client/cache-hit bytes for a served chunk.

        Extracted from ``stream`` to keep its cyclomatic complexity within the
        lint limit. Cache-hit bytes count only actually-served bytes (not the
        full block size) so the documented invariant
        ``cache_hit_bytes ⊆ client_bytes`` holds even for partial-range reads.
        """
        entry.served = True
        role = "background" if background else "playback"
        metrics = get_transfer_metrics()
        metrics.add_client_bytes(len(chunk), role)
        if from_cache:
            metrics.add_cache_hit_bytes(len(chunk), role)

    async def _unpin(self, entry: _CacheEntry) -> None:
        async with self._lock:
            entry.pinned_count -= 1
            self._mem_cond.notify_all()

    async def _acquire_block(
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
    ) -> Tuple[_CacheEntry, Optional[_Job], bool]:
        """Pin the cache entry for one block, waiting for its fetch if needed.

        Returns ``(entry, job, from_cache)``. ``from_cache`` is True when the
        entry was found already cached by ``_attach_cached_locked`` on any
        retry iteration (i.e. no provider fetch was needed for this reader).
        """
        cache_key = (key, cur_blk)
        entry: Optional[_CacheEntry] = None
        job: Optional[_Job] = None
        from_cache: bool = False
        _acquire_attempts = 0

        # Retry if a prefetch entry was evicted before we pinned it:
        # re-acquiring attaches demand (or creates a fresh demand job
        # pinned at completion), so the second pass is guaranteed.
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
                )
                if entry is not None:
                    from_cache = True
                else:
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
                await asyncio.shield(job.future)

                async with self._lock:
                    entry = self._cache.get(cache_key)
                    if entry is not None:
                        self._cache.move_to_end(cache_key)
                    # else: evicted before pinning; loop re-acquires.

        return entry, job, from_cache

    def _attach_cached_locked(
        self, key: str, cache_key: Tuple[str, int], cur_blk: int, now: float,
        background: bool = False,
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
            e.pinned_count += 1
            self.on_cache_hit(key, cur_blk)
            return e
        return None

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
        job = self._jobs.get(job_map_key)
        if job is not None:
            job.consumers.add(consumer_token)
            job.demand_consumers.add(consumer_token)
            registered_jobs[job_map_key] = job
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
            registered_jobs[job_map_key] = job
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
        existing_job = self._jobs.get(ahead_job_key)
        if existing_job is not None:
            existing_job.consumers.add(consumer_token)
            registered_jobs[ahead_job_key] = existing_job
        else:
            new_job = _Job(
                job_key, ahead_blk, blk_off, blk_len, fetch, priority=1,
                cache_key=key, account_id=account_id, background=background,
            )
            new_job.consumers.add(consumer_token)
            self._jobs[ahead_job_key] = new_job
            registered_jobs[ahead_job_key] = new_job
            self.on_prefetch_scheduled(key, ahead_blk)

    async def _release_registered_jobs(
        self,
        registered_jobs: Dict[Tuple[str, int], _Job],
        consumer_token: object,
    ) -> None:
        async with self._lock:
            for j in list(registered_jobs.values()):
                self._release_consumer_locked(j, consumer_token)
            registered_jobs.clear()
            self._mem_cond.notify_all()
            self._maybe_start_workers()

    def _release_consumer_locked(self, j: _Job, consumer_token: object) -> None:
        was_demand = consumer_token in j.demand_consumers
        j.consumers.discard(consumer_token)
        j.demand_consumers.discard(consumer_token)
        if was_demand and j.future.done() and not j.future.cancelled() and j.future.exception() is None:
            cached = self._cache.get((j.cache_key, j.block_index))
            if cached is not None and cached.pinned_count > 0:
                cached.pinned_count -= 1

        if len(j.consumers) == 0:
            if not j.started:
                self._jobs.pop((j.key, j.block_index), None)
                if not j.future.done():
                    j.future.cancel()
            elif not j.future.done() and j.fetch_task and not j.fetch_task.done():
                j.fetch_task.cancel()

    @staticmethod
    async def _wait_for_workers(tasks_to_wait: list[asyncio.Task]) -> None:
        if not tasks_to_wait:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks_to_wait, return_exceptions=True),
                timeout=5.0,
            )
        except asyncio.TimeoutError:
            for t in tasks_to_wait:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks_to_wait, return_exceptions=True)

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
                    job.fetch_task.cancel()
                if not job.future.done():
                    job.future.cancel()
            self._mem_cond.notify_all()
            tasks_to_wait = list(self._worker_tasks)

        await self._wait_for_workers(tasks_to_wait)

        async with self._lock:
            for job in list(self._jobs.values()):
                if not job.future.done():
                    job.future.cancel()
            self._jobs.clear()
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
