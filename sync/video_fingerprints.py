"""Bounded Telegram video fingerprint extraction for scene lookup."""

from __future__ import annotations

import atexit
import http.server
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from io import BytesIO
from typing import Any, Callable, NamedTuple, Optional
from urllib.parse import quote
import logging

import httpx
from common import transfer_priority
from common import phash_range_cache
from common import range_probe
from common.transfer_priority import PlaybackDeferred, SourceUnavailableDeferred
from common.telegram_transfer_budget import (
    DailyTelegramTransferBudgetExceeded,
    DailyTelegramTransferBudgetUnavailable,
    refund_telegram_fingerprint_bytes,
    reserve_telegram_fingerprint_bytes,
)
from resolver.transfer_metrics import emit_sync_transfer_record, get_transfer_metrics

logger = logging.getLogger(__name__)


from sync import fingerprint_mp4 as _fingerprint_mp4  # noqa: E402

# Re-export the previous helper names for callers that import this facade.
TELEGRAM_BLOCK_BYTES = _fingerprint_mp4.TELEGRAM_BLOCK_BYTES
_box_header = _fingerprint_mp4._box_header
_FaststartMP4 = _fingerprint_mp4._FaststartMP4
_RangeHandler = _fingerprint_mp4._RangeHandler
_relocated_moov = _fingerprint_mp4._relocated_moov
_top_level_layout = _fingerprint_mp4._top_level_layout

DEFAULT_BYTE_BUDGET = 256 * 1024 * 1024
# How often one running transfer re-measures the aggregate range cache against
# PHASH_RANGE_CACHE_MAX_BYTES. Scanning is a directory walk, so it is throttled;
# between checks the cache can overshoot by at most the block being fetched.
CACHE_CAP_CHECK_SECONDS = 60.0
DEFAULT_TIMEOUT_SECONDS = 1200
# Telegram charges a full round trip per range request, so a film read end to end
# costs one request per block: 128 KiB meant ~160 requests and a minute for a
# 20 MB file. A block also covers every seek, and a pHash seeks 25 times, so the
# block cannot be large: at 4 MiB the discarded prefixes alone exhausted the
# per-film byte allowance. One MiB is the compromise.
PREFETCH_BYTES = 1024 * 1024
MIN_PREFETCH_BYTES = 64 * 1024
MAX_PREFETCH_BYTES = 16 * 1024 * 1024
# A range response ends where the adaptive window ends, and FFmpeg reports
# "Stream ends prematurely" instead of asking for the rest. One frame may
# therefore be read again with a wider window before the film fails: the blocks
# already fetched stay in the gateway cache, so a retry only costs what it adds.
# The last scale lifts the window entirely, which is what a stuck frame needs.
FRAME_WINDOW_SCALES: tuple[Optional[float], ...] = (1.0, 2.0, 4.0, 8.0, None)
DEFAULT_ML_FRAME_WIDTH = 960
MIN_ML_FRAME_WIDTH = 320
MAX_ML_FRAME_WIDTH = 1920
DEFAULT_ML_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_ML_MAX_FRAMES = 25
# Extra ML-only frames sit between pHash positions, so a job can hold up to twice
# the montage. They cost a decode each and never change the fingerprint.
MAX_ML_FRAMES = 50
MAX_ML_EXTRA_SAMPLES = 1

_ACTIVE_ML_DIRS_LOCK = threading.Lock()
_ACTIVE_ML_DIRS: set[str] = set()


def cleanup_active_ml_dirs() -> None:
    """Remove any temporary ML frame directories registered by this process."""
    with _ACTIVE_ML_DIRS_LOCK:
        dirs = list(_ACTIVE_ML_DIRS)
        _ACTIVE_ML_DIRS.clear()
    for path in dirs:
        shutil.rmtree(path, ignore_errors=True)


atexit.register(cleanup_active_ml_dirs)


def prefetch_bytes() -> int:
    """Upstream block size for one range request, tuned with PHASH_PREFETCH_BYTES."""
    raw = os.environ.get("PHASH_PREFETCH_BYTES")
    if raw is None:
        return PREFETCH_BYTES
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return PREFETCH_BYTES
    return max(MIN_PREFETCH_BYTES, min(MAX_PREFETCH_BYTES, value))


BLOCK_TIMEOUT_SECONDS = 60.0
MIN_BLOCK_TIMEOUT_SECONDS = 10.0
MAX_BLOCK_TIMEOUT_SECONDS = 300.0
BLOCK_ATTEMPTS = 3
MAX_BLOCK_ATTEMPTS = 5


def block_timeout_seconds() -> float:
    """How long one range block may stall before it is retried (PHASH_BLOCK_TIMEOUT_SECONDS)."""
    raw = os.environ.get("PHASH_BLOCK_TIMEOUT_SECONDS")
    if raw is None:
        return BLOCK_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return BLOCK_TIMEOUT_SECONDS
    return max(MIN_BLOCK_TIMEOUT_SECONDS, min(MAX_BLOCK_TIMEOUT_SECONDS, value))


def block_attempts() -> int:
    """Attempts per range block before the job fails (PHASH_BLOCK_ATTEMPTS)."""
    raw = os.environ.get("PHASH_BLOCK_ATTEMPTS")
    if raw is None:
        return BLOCK_ATTEMPTS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return BLOCK_ATTEMPTS
    return max(1, min(MAX_BLOCK_ATTEMPTS, value))


class RangeBlockError(RuntimeError):
    """A range block could not be fetched and retrying will not help."""


class RetryableRangeBlockError(RangeBlockError):
    """A range block failed in a way that another attempt can survive."""


class FingerprintBudgetExceeded(RuntimeError):
    """The cumulative upstream transfer allowance for this job is exhausted."""


class FrameDecodeFailed(RuntimeError):
    """ffmpeg was served the film and still could not decode a frame from it.

    The name separates a container that cannot be decoded from a transfer that was
    cut short: ``_raise_frame_failure`` has already ruled out every deferral and every
    budget it recognises, so what is left says something about these bytes. Re-running
    it samples the same positions in the same file and gets the same refusal.
    """


def _stash_sample_times(duration: float) -> list[float]:
    """Keep Stash's float operation order for its 25 center-90% samples."""
    offset = 0.05 * duration
    step_size = (0.90 * duration) / 25
    return [offset + (index * step_size) for index in range(25)]


class FingerprintBudget:
    """Range gateway that never asks Telegram for more than the remaining cap."""

    def __init__(self, video_id: str, *, budget: int = DEFAULT_BYTE_BUDGET,
                 resolver_url: Optional[str] = None,
                 max_bytes_per_second: Optional[int | Callable[[], int]] = None,
                 allow_rate_above_configured: bool = False,
                 cache_dir: Optional[str] = None, cache_id: Optional[str] = None,
                 variant: Optional[str] = None):
        base = (resolver_url or os.environ.get("RESOLVER_API_URL") or "http://resolver:8090").rstrip("/")
        self.base_url = base if base.endswith("/admin") else base + "/admin"
        self.video_id = video_id
        self.variant = str(variant).strip() if variant and str(variant).strip().lower() != "original" else None
        stream_query = "mode=proxy"
        if self.variant:
            stream_query += f"&variant={quote(self.variant, safe='')}"
        self.stream_url = f"{self.base_url}/play/{quote(video_id, safe=':-_')}/stream?{stream_query}"
        self.budget = max(0, int(budget))
        self.bytes_read = 0
        self.total_size: Optional[int] = None
        self.lock = threading.Lock()
        self.cache_segments: list[tuple[int, bytes]] = []
        # A block only becomes readable once its download finished, so concurrent
        # FFmpeg connections on this budget used to each fetch the same block.
        # One slot per block in flight, owned by the thread that fills it.
        self._block_gate = threading.Lock()
        self._inflight_blocks: dict[int, tuple[int, threading.Event]] = {}
        # Who paid for each block this transfer fetched, and which consumers that trip
        # already served. The trip is the real transfer; every further consumer of the
        # same block is one download that never happened. Owned by ``_trip_lock``.
        self._block_trips: dict[int, tuple[int, set[int]]] = {}
        self._trip_lock = threading.Lock()
        self.prefetch_bytes = prefetch_bytes()
        self.http_client = httpx
        self.max_bytes_per_second = max_bytes_per_second
        self.allow_rate_above_configured = bool(allow_rate_above_configured)
        self.cache_dir = None
        self.cache_root = None
        self.usage_path = None
        self._cache_pin: Optional[int] = None
        self._next_cap_check = 0.0
        self._cache_over_cap = False
        # A block the disk left unusable is forgotten for this transfer, and a write
        # that never landed keeps its bytes in RAM: a full cache directory may cost a
        # cached copy, never a paid-for read, and never a hit on half a block.
        self._rejected_blocks: set[int] = set()
        self._cache_write_failures = 0
        if cache_dir and cache_id:
            cache_identity = (
                f"{cache_id}\0{video_id}\0{self.variant}"
                if self.variant
                else f"{cache_id}\0{video_id}"
            )
            identity = hashlib.sha256(cache_identity.encode("utf-8")).hexdigest()
            self.cache_dir = os.path.join(cache_dir, identity)
            os.makedirs(self.cache_dir, mode=0o700, exist_ok=True)
            self.cache_root = cache_dir
            # Pin the entry before reading its ledger: a byte-budget pass running
            # now must not take the blocks this transfer is about to serve.
            self._cache_pin = phash_range_cache.acquire_pin(self.cache_dir)
            self.usage_path = os.path.join(self.cache_dir, "usage.json")
            self.bytes_read = self._read_reserved_bytes()
            if not os.path.exists(self.usage_path):
                self._write_usage()
        # Opt-in, fail-silent repeat-fetch measurement (Etap 3A); None when disabled.
        # The role tag is the running process's own, so a resolver child that
        # imports this gateway is never booked to sync.
        self._probe = range_probe.new_probe(
            cache_root=cache_dir, video_id=video_id, variant=self.variant,
            cache_id=cache_id)
        if self._probe is not None and self.total_size is not None:
            self._probe.note_size(self.total_size)

    def _read_reserved_bytes(self) -> int:
        assert self.usage_path is not None
        try:
            with open(self.usage_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if (not isinstance(data, dict) or type(data.get("bytes_reserved")) is not int
                    or data["bytes_reserved"] < 0
                    or type(data.get("updated_at")) not in (int, float)):
                raise ValueError("Invalid pHash transfer ledger")
            recorded_size = data.get("total_size")
            if recorded_size is not None and (
                    type(recorded_size) is not int or recorded_size <= 0):
                raise ValueError("Invalid pHash transfer ledger")
            if recorded_size is not None:
                self.total_size = recorded_size
            return data["bytes_reserved"]
        except FileNotFoundError:
            return 0

    def _configured_rate(self) -> Optional[int]:
        configured_rate = self.max_bytes_per_second
        if callable(configured_rate):
            configured_rate = configured_rate()
        return max(1, int(configured_rate)) if configured_rate is not None else None

    def _reserve(self, byte_count: int) -> bool:
        """Persist the charge before network I/O so crashes cannot reset the cap."""
        with self.lock:
            configured_rate = self._configured_rate()
            if self.bytes_read + byte_count > self.budget:
                return False
            reserve_telegram_fingerprint_bytes(
                byte_count, max_bytes_per_second=configured_rate,
                allow_rate_above_configured=self.allow_rate_above_configured,
            )
            self.bytes_read += byte_count
            if self.usage_path is not None:
                try:
                    self._write_usage()
                except OSError as exc:
                    # The cap only holds across attempts while the charge is on disk.
                    # A ledger the full disk refused is a reservation that never was:
                    # keeping it would let a resumed attempt pay for these bytes twice.
                    logger.warning("pHash transfer ledger could not record %d bytes (%s), "
                                   "releasing the reservation", byte_count, type(exc).__name__)
                    self.bytes_read -= byte_count
                    self._release_reservation(byte_count, configured_rate)
                    return False
            return True

    def _release_reservation(self, byte_count: int, configured_rate: Optional[int]) -> None:
        """Hand bytes back to the shared daily cap; never raises."""
        try:
            refund_telegram_fingerprint_bytes(
                byte_count, max_bytes_per_second=configured_rate,
                allow_rate_above_configured=self.allow_rate_above_configured,
            )
        except Exception:
            logger.debug("Could not release an unrecorded fingerprint reservation", exc_info=True)

    def _refund_reservation(self, byte_count: int) -> None:
        """Undo a reservation for an explicit deferred 425 (no media bytes sent)."""
        with self.lock:
            self.bytes_read = max(0, self.bytes_read - int(byte_count))
            if self.usage_path is not None:
                # A ledger the disk cannot take keeps the older, larger charge, so a
                # resumed attempt spends less rather than paying for bytes twice.
                try:
                    self._write_usage()
                except OSError:
                    logger.debug("Could not persist the refunded pHash ledger", exc_info=True)
            if self._probe is not None:
                self._probe.note_refund(int(byte_count))
            self._release_reservation(int(byte_count), self._configured_rate())

    def _write_usage(self) -> None:
        payload = json.dumps({
            "bytes_reserved": self.bytes_read,
            "total_size": self.total_size,
            "updated_at": time.time(),
        }).encode("utf-8")
        fd, temporary = tempfile.mkstemp(prefix="usage-", dir=self.cache_dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.usage_path)
            directory_fd = os.open(self.cache_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _cached_block(self, start: int, offset: int, size: int) -> Optional[tuple[bytes, int]]:
        """Read one window of a persisted block: at most `size` bytes from `offset`.

        Returns the window together with the stored block size, or None when the block
        was never persisted.  The size comes back because the caller still has to reject
        a block that outgrew its slot, which a bounded read can no longer see.  A block
        that cannot be read at all, or that stops short of the bytes it claims, is
        dropped from the cache here rather than served: only a missing block is None
        without a trace.
        """
        if self.cache_dir is None:
            return None
        path = os.path.join(self.cache_dir, f"{start}.range")
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        except OSError as exc:
            self._reject_block(start, f"cannot be opened ({type(exc).__name__})")
            return None
        try:
            stored = os.fstat(fd).st_size
            wanted = min(size, stored - offset)
            window = bytearray()
            while len(window) < wanted:
                # A short read is allowed on a regular file; only an empty one is the end.
                try:
                    chunk = os.pread(fd, wanted - len(window), offset + len(window))
                except OSError as exc:
                    self._reject_block(start, f"read failed at {offset + len(window)} "
                                              f"({type(exc).__name__})")
                    return None
                if not chunk:
                    break
                window.extend(chunk)
            if 0 < wanted != len(window):
                self._reject_block(start, f"gave {len(window)} of {wanted} requested bytes")
                return None
            return bytes(window), stored
        finally:
            os.close(fd)

    def _reject_block(self, start: int, detail: str) -> None:
        """Rule a persisted block unusable, so neither this read nor a racing one trusts it."""
        self._rejected_blocks.add(start)
        if self.cache_dir is not None:
            try:
                os.unlink(os.path.join(self.cache_dir, f"{start}.range"))
            except OSError:
                pass
        logger.warning("Ignoring unusable pHash range block %s: %s", start, detail)

    def _remember_block(self, start: int, data: bytes) -> None:
        """Hold a paid-for block in memory so a failing disk cannot lose its bytes."""
        with self.lock:
            self.cache_segments = [segment for segment in self.cache_segments
                                   if segment[0] != start]
            self.cache_segments.append((start, data))

    def _store_block(self, start: int, data: bytes) -> None:
        if self.cache_dir is None:
            self._remember_block(start, data)
            return
        try:
            self._persist_block(start, data)
        except OSError as exc:
            self._cache_write_failures += 1
            self._remember_block(start, data)
            log = logger.warning if self._cache_write_failures == 1 else logger.debug
            log("pHash range block %s could not be cached (%s), serving it from memory",
                start, type(exc).__name__)

    def _persist_block(self, start: int, data: bytes) -> None:
        fd, temporary = tempfile.mkstemp(prefix="range-", dir=self.cache_dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                written = handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
                # A write that reported success it did not deliver must not be the
                # next reader's cache hit: publish only a verified, complete block.
                if written != len(data) or os.fstat(handle.fileno()).st_size != len(data):
                    raise OSError("pHash range block was written short")
            os.replace(temporary, os.path.join(self.cache_dir, f"{start}.range"))
            self._rejected_blocks.discard(start)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _published_block(self, fetch_start: int, cursor: int) -> bool:
        """Whether a finished fetch already covers `cursor`, checked without reading it."""
        if fetch_start in self._rejected_blocks:
            return False
        with self.lock:
            for cached_start, cached_data in self.cache_segments:
                if cached_start == fetch_start and cursor < cached_start + len(cached_data):
                    return True
        if self.cache_dir is None:
            return False
        try:
            stored = os.stat(os.path.join(self.cache_dir, f"{fetch_start}.range")).st_size
        except OSError:
            return False
        return fetch_start <= cursor < fetch_start + stored

    def _block_wait_seconds(self) -> float:
        """How long a follower waits for the leader before fetching the block itself."""
        return min(DEFAULT_TIMEOUT_SECONDS, block_timeout_seconds() * block_attempts())

    def _await_block(self, fetch_start: int, cursor: int) -> bool:
        """Gate one aligned block, so readers racing on it pay for it once.

        True means the caller should retry the cache, False that it now owns the
        block and must release it in a ``finally``. A follower whose leader is
        still fetching when the wait expires downloads the block itself rather
        than holding its FFmpeg connection open any longer.
        """
        with self._block_gate:
            waiting = self._inflight_blocks.get(fetch_start)
        if waiting is None:
            if self._published_block(fetch_start, cursor):
                return True
            with self._block_gate:
                waiting = self._inflight_blocks.get(fetch_start)
                if waiting is None:
                    self._inflight_blocks[fetch_start] = (threading.get_ident(),
                                                           threading.Event())
                    return False
        _owner, done = waiting
        return done.wait(self._block_wait_seconds()) or self._published_block(fetch_start, cursor)

    def _release_block(self, fetch_start: int) -> None:
        """Hand a finished - or failed - block to the threads that waited on it."""
        with self._block_gate:
            waiting = self._inflight_blocks.get(fetch_start)
            if waiting is None or waiting[0] != threading.get_ident():
                return
            del self._inflight_blocks[fetch_start]
        waiting[1].set()

    def _claim_block(self, fetch_start: int) -> None:
        """Say who is paying for this block, before anybody can be served from it.

        Claimed while the caller still owns the block gate's registration and the block
        is therefore not published yet, so the payer is on record before a follower can
        read it. A reader that never reaches the network claims nothing and books nothing.
        """
        token = threading.get_ident()
        with self._trip_lock:
            self._block_trips[fetch_start] = (token, {token})

    def _forget_block(self, fetch_start: int) -> None:
        """Drop a claim whose trip failed, so the reader that pays next is the payer.

        Only the claimer may drop it: a reader that failed on its byte budget while
        another thread was mid-fetch must not delete that thread's claim.
        """
        with self._trip_lock:
            trip = self._block_trips.get(fetch_start)
            if trip is not None and trip[0] == threading.get_ident():
                del self._block_trips[fetch_start]

    def _note_block_served(self, fetch_start: int, block_bytes: int) -> None:
        """Book what a served block cost and what it spared.

        The saving is booked at the serve, never at the wait: a leader that failed, was
        abandoned or delivered nothing stores no block, so nothing is served from it and
        nothing is booked. Each consumer is counted once per block, so the one that paid
        absorbs the trip and a second read of the same block spares nothing extra. A
        block this transfer never paid for - an earlier job's cached ranges - has no claim
        here and books nothing at all: that sharing is not measured, and the report says
        so instead of guessing a saving.
        """
        with self._trip_lock:
            trip = self._block_trips.get(fetch_start)
            if trip is None:
                return
            _payer, served = trip
            token = threading.get_ident()
            if token in served:
                return
            served.add(token)
        get_transfer_metrics().add_sync_shared_serve(block_bytes)

    def _check_playback_gate(self) -> None:
        if transfer_priority.priority_enabled() and transfer_priority.playback_active():
            raise PlaybackDeferred("pHash transfer deferred for active playback")

    def load_size(self) -> int:
        if self.total_size is not None:
            return self.total_size
        self._check_playback_gate()
        headers = transfer_priority.background_request_headers("phash")
        with self.http_client.stream("HEAD", self.stream_url, headers=headers, timeout=15.0) as response:
            status = int(getattr(response, "status_code", 0) or 0)
            reason = transfer_priority.deferred_reason(status, getattr(response, "headers", {}) or {})
            if reason == "playback":
                raise PlaybackDeferred("Resolver deferred pHash size probe during playback")
            if reason == "source_unavailable":
                raise SourceUnavailableDeferred("Resolver deferred pHash size probe because source is unavailable")
            response.raise_for_status()
            raw = response.headers.get("content-length")
            if not raw or not raw.isdigit():
                raise ValueError("Resolver did not provide a video size")
            self.total_size = int(raw)
        if self._probe is not None:
            self._probe.note_size(self.total_size)
        if self.usage_path is not None:
            self._write_usage()
        return self.total_size

    def _validated_range(self, start: int, requested_end: int) -> int:
        if self.total_size is None:
            self.load_size()
        assert self.total_size is not None
        if start < 0 or start >= self.total_size:
            raise ValueError("Invalid Telegram byte range")
        requested_end = min(requested_end, self.total_size - 1)
        if requested_end < start:
            raise ValueError("Invalid Telegram byte range")
        return requested_end

    def _memory_step(self, cursor: int, data: bytearray, target_length: int) -> tuple[int, int, int]:
        """Serve from in-memory segments. Returns (bytes served, fetch_start, fetch_length)."""
        with self.lock:
            cached = next((
                (cached_start, cached_data) for cached_start, cached_data in self.cache_segments
                if cached_start <= cursor < cached_start + len(cached_data)
            ), None)
            if cached:
                cached_start, cached_data = cached
                take = min(target_length - len(data), cached_start + len(cached_data) - cursor)
                data.extend(cached_data[cursor - cached_start:cursor - cached_start + take])
                if self._probe is not None:
                    self._probe.note_local_read("ram", cursor, cursor + take, take, len(cached_data))
                self._note_block_served(cached_start, len(cached_data))
                return take, 0, 0
            # Fetch a bounded block and serve FFmpeg's smaller reads from cache.
            fetch_start = cursor // self.prefetch_bytes * self.prefetch_bytes
            fetch_end = min(
                fetch_start + self.prefetch_bytes - 1,
                self.total_size - 1,
            )
            return 0, fetch_start, fetch_end - fetch_start + 1

    def _disk_step(self, fetch_start: int, cursor: int, data: bytearray,
                   target_length: int, length: int) -> int:
        """Serve from a persisted aligned block. Returns the number of bytes served (0 when unused)."""
        # FFmpeg asks for a few dozen kilobytes while a block is a megabyte: read the
        # window this iteration can use, never the whole persisted block.
        window = self._cached_block(fetch_start, cursor - fetch_start,
                                    min(target_length - len(data), length))
        if window is None:
            return 0
        cached_block, stored = window
        if stored > length:
            raise ValueError("Cached pHash range has an unexpected size")
        if stored < length:
            # A block the disk left short is not an answer to this read: drop it and
            # fetch the whole slot, instead of serving a prefix and calling it a hit.
            self._reject_block(fetch_start, f"holds {stored} of {length} bytes")
            return 0
        if not (fetch_start <= cursor < fetch_start + stored):
            return 0
        take = min(len(cached_block), target_length - len(data), fetch_start + stored - cursor)
        data.extend(cached_block[:take])
        if self._probe is not None:
            self._probe.note_local_read("disk", cursor, cursor + take, take, stored)
        self._note_block_served(fetch_start, stored)
        return take

    def release_cache_pin(self) -> None:
        """Hand this entry back to the byte budget once the transfer is over."""
        phash_range_cache.release_pin(self._cache_pin)
        self._cache_pin = None

    def __del__(self) -> None:
        # A transfer that died between its constructor and its ``finally`` must not
        # leave the entry pinned for the whole life of a long-running worker.
        self.release_cache_pin()

    def _cache_cap_blocks_fetch(self) -> bool:
        """Whether the aggregate range-cache cap is reached and no new block may be reserved.

        Blocks already on disk still serve: the cap bounds what the background adds,
        it never interrupts a transfer that can continue from its own cache.
        """
        if self.cache_root is None:
            return False
        cap = phash_range_cache.configured_byte_cap()
        if cap <= 0:
            self._cache_over_cap = False
            return False
        now = time.monotonic()
        if self._next_cap_check > now:
            return self._cache_over_cap
        self._next_cap_check = now + CACHE_CAP_CHECK_SECONDS
        outcome = phash_range_cache.purge_over_byte_budget(self.cache_root, cap)
        if outcome.removed:
            logger.info("Evicted %d range blocks over the %d byte pHash cache cap",
                        outcome.removed, cap)
        elif outcome.over_cap:
            logger.warning("pHash range cache is %d bytes over its %d byte cap, %d bytes of it "
                           "pinned by live transfers; stopping new fetches",
                           outcome.bytes_used - cap, cap, outcome.pinned_bytes)
        self._cache_over_cap = outcome.over_cap
        return self._cache_over_cap

    def _budgeted_length(self, length: int) -> Optional[int]:
        """Clamp a fetch to the remaining budget and reserve it. Returns None when the fetch loop must stop."""
        # Cached local blocks were already served above; only a new network
        # reservation/debit waits for the viewer.  Nothing is charged when we
        # defer, so retry/resume never pays twice.
        self._check_playback_gate()
        if self._cache_cap_blocks_fetch():
            raise FingerprintBudgetExceeded("pHash range cache byte cap exhausted")
        remaining = self.budget - self.bytes_read
        if remaining <= 0:
            if self.cache_dir is None:
                return None
            raise FingerprintBudgetExceeded("Video fingerprint byte budget exhausted")
        # Persistent cache entries have fixed, aligned ranges. Do not create
        # a short final entry that a later attempt could mistake for a full block.
        if self.cache_dir is not None and remaining < length:
            raise FingerprintBudgetExceeded("Video fingerprint byte budget exhausted")
        length = min(length, remaining)
        if not self._reserve(length):
            return None
        return length

    def _reserve_retry_attempt(self, fetch_start: int, length: int) -> None:
        """Charge a retry before its I/O, the way ``_budgeted_length`` charged the first attempt.

        The first attempt spent its reservation on the bytes it sent (or lost), so
        it cannot also cover a second block on the wire. Without this the attempt
        loop turned ``PHASH_BLOCK_ATTEMPTS`` into a multiplier the daily cap, the
        rate limit and the playback gate never saw. The gate is checked before the
        charge so a yield books nothing it did not send, and the cache cap is not
        re-queried: a retry refills the same range the first attempt was sized for.
        """
        self._check_playback_gate()
        if not self._reserve(length):
            raise FingerprintBudgetExceeded("Video fingerprint byte budget exhausted")
        if self._probe is not None:
            self._probe.note_reserve(fetch_start, length)

    def _download_block(self, fetch_start: int, length: int) -> bytes:
        """Fetch one range block, retrying a stalled or dropped connection.

        A deep seek can queue behind the fingerprint limiter or a playback read,
        and a single stalled block used to fail the whole job - which then retried
        the entire film. Retry the block instead, paying for each attempt before
        it opens its socket: a retry costs the block it sends, not the block it
        replaces.
        """
        end = fetch_start + length - 1
        attempts = block_attempts()
        last_error: Optional[BaseException] = None
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                self._reserve_retry_attempt(fetch_start, length)
            try:
                return self._stream_block(fetch_start, end, length, attempt)
            except (PlaybackDeferred, SourceUnavailableDeferred):
                # The deferred 425 carried no bytes: release this attempt's
                # pre-charge before yielding, so resuming does not pay for it.
                self._refund_reservation(length)
                raise
            except (httpx.TimeoutException, httpx.TransportError, TimeoutError,
                    ConnectionError, RetryableRangeBlockError) as exc:
                last_error = exc
                logger.warning(
                    "pHash range block %s-%s attempt %d/%d failed (%s)",
                    fetch_start, end, attempt, attempts, type(exc).__name__,
                )
                if attempt < attempts:
                    time.sleep(min(5.0, float(attempt)))
        raise RuntimeError(
            f"pHash range block {fetch_start}-{end} failed after {attempts} attempt(s): "
            f"{type(last_error).__name__}: {last_error}"
        ) from last_error

    def _stream_block(self, fetch_start: int, end: int, length: int, attempt: int = 1) -> bytes:
        headers = {"Range": f"bytes={fetch_start}-{end}"}
        headers.update(transfer_priority.background_request_headers("phash"))
        chunk_data = bytearray()
        delivered = False
        try:
            with self.http_client.stream(
                "GET", self.stream_url,
                headers=headers,
                timeout=block_timeout_seconds(),
            ) as response:
                status = int(getattr(response, "status_code", 0) or 0)
                reason = transfer_priority.deferred_reason(
                    status, getattr(response, "headers", {}) or {},
                )
                if reason == "playback":
                    raise PlaybackDeferred("Resolver deferred pHash range during playback")
                if reason == "source_unavailable":
                    raise SourceUnavailableDeferred("Resolver deferred pHash range because source is unavailable")
                if status != 206:
                    message = f"Resolver answered {status} for bytes {fetch_start}-{end}"
                    if status in (408, 429) or status >= 500:
                        raise RetryableRangeBlockError(message)
                    raise RangeBlockError(message)
                content_range = str(response.headers.get("content-range") or "")
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
                if not match or tuple(map(int, match.groups())) != (fetch_start, end, self.total_size):
                    raise RangeBlockError(
                        f"Resolver returned an unexpected byte range for {fetch_start}-{end}: "
                        f"{content_range or 'no content-range'}"
                    )
                for chunk in response.iter_bytes():
                    if len(chunk_data) + len(chunk) > length:
                        raise RangeBlockError("Resolver exceeded the requested range")
                    chunk_data.extend(chunk)
                if len(chunk_data) != length:
                    raise RetryableRangeBlockError(
                        f"Resolver returned {len(chunk_data)} of {length} bytes for "
                        f"{fetch_start}-{end}"
                    )
                delivered = True
        finally:
            # One HTTP response = one event, retries included: repeated *received*
            # bytes are what the offline report compares against the union.
            if self._probe is not None:
                self._probe.note_network(fetch_start, end + 1, len(chunk_data), attempt)
            # The transfer ledger is the same view without the opt-in probe: every byte
            # the wire carried, and a block only where one actually arrived.
            get_transfer_metrics().note_sync_range_response(len(chunk_data), delivered)
        return bytes(chunk_data)

    def close_probe(self, state: str = "ended") -> None:
        """Best-effort end marker for the optional range probe; never raises."""
        try:
            if self._probe is not None:
                self._probe.note_end(state)
        except Exception:
            logger.debug("Range probe could not record the job end", exc_info=True)

    def fetch(self, start: int, requested_end: int) -> tuple[int, bytes]:
        requested_end = self._validated_range(start, requested_end)

        target_length = requested_end - start + 1
        data = bytearray()
        cursor = start
        while len(data) < target_length:
            served, fetch_start, length = self._memory_step(cursor, data, target_length)
            if served:
                cursor += served
                continue
            served = self._disk_step(fetch_start, cursor, data, target_length, length)
            if served:
                cursor += served
                continue
            if self._await_block(fetch_start, cursor):
                continue
            try:
                length = self._budgeted_length(length)
                if length is None:
                    break
                # The payer is on record before the network call, so the only trip a
                # served block can be credited to is one that was actually paid for.
                self._claim_block(fetch_start)
                if self._probe is not None:
                    self._probe.note_reserve(fetch_start, length)
                self._store_block(fetch_start, self._download_block(fetch_start, length))
            except BaseException:
                # A trip that paid for nothing must not be the trip later serves are
                # credited to: whoever fetches this block next is its payer.
                self._forget_block(fetch_start)
                raise
            finally:
                self._release_block(fetch_start)
        if not data:
            raise FingerprintBudgetExceeded("Video fingerprint byte budget exhausted")
        return start + len(data) - 1, bytes(data)


def _stash_phash(image) -> str:
    """Use the repository's pinned Stash-compatible implementation."""
    from stash_phash.phash import perception_hash

    return f"{perception_hash(image):016x}"


class _PhashDeps(NamedTuple):
    shutil: Any
    Image: Any
    combine_images: Callable
    compute_dhash: Callable
    is_black_image: Callable
    is_bumper_hash: Callable
    get_bumper_hashes: Callable
    valid_thumbnail_bytes: Callable


def _load_phash_dependencies() -> _PhashDeps:
    import shutil
    from PIL import Image
    from stash_phash.video import combine_images
    from common.image_utils import compute_dhash, is_black_image, is_bumper_hash
    from sync.thumbnails import _get_cached_bumper_hashes, _valid_thumbnail_bytes
    return _PhashDeps(shutil, Image, combine_images, compute_dhash, is_black_image,
                      is_bumper_hash, _get_cached_bumper_hashes, _valid_thumbnail_bytes)


def _phash_api_base(resolver_url: Optional[str]) -> str:
    resolved_base = (resolver_url or os.environ.get("RESOLVER_API_URL") or "http://resolver:8090").rstrip("/")
    return resolved_base if resolved_base.endswith("/admin") else resolved_base + "/admin"


def _choose_phash_variant(video_id: str, variant: Optional[str], api_base: str) -> tuple[Optional[str], Optional[int]]:
    chosen_variant = None
    original_size = None
    if variant == "auto":
        try:
            from common.video_variants import fetch_and_select_best_variant_with_meta
            chosen_variant, original_size = fetch_and_select_best_variant_with_meta(
                api_base, video_id, purpose="phash",
            )
        except Exception:
            chosen_variant = None
    elif variant and str(variant).strip().lower() != "original":
        chosen_variant = str(variant).strip()
    return chosen_variant, original_size


def _emit_phash_size(size_sink: Optional[Callable[[int], None]], chosen_variant: Optional[str],
                     original_size: Optional[int], total_size: Optional[int]) -> None:
    if size_sink is None:
        return
    if chosen_variant is not None:
        if original_size is not None and original_size > 0:
            try:
                size_sink(int(original_size))
            except Exception:
                logger.debug("Ignored exception in telegram_phash", exc_info=True)
    elif total_size is not None:
        try:
            size_sink(int(total_size))
        except Exception:
            logger.debug("Ignored exception in telegram_phash", exc_info=True)


def _start_range_server(budget: FingerprintBudget, duration: Optional[float] = None):
    """Serve one film to FFmpeg, sizing responses to the media around each seek."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    try:
        virtual_mp4 = _FaststartMP4(budget)
    except BaseException:
        server.server_close()
        raise
    server.fingerprint_budget = budget
    server.virtual_mp4 = virtual_mp4
    server.request_ranges = []
    server.transfer_error = None
    server.video_duration = duration
    server.range_window_scale = 1.0
    server.truncated_responses = 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _raise_frame_failure(server, budget: FingerprintBudget, result) -> None:
    """Raise the most specific error for a failed ffmpeg frame extraction."""
    raw_transfer_error = getattr(server, "transfer_error", None)
    transfer_error = str(raw_transfer_error or "").lower()
    if ("playback deferred" in transfer_error
            or "deferred for active playback" in transfer_error):
        raise PlaybackDeferred("pHash transfer deferred for active playback")
    if ("source unavailable" in transfer_error
            or "source_unavailable" in transfer_error):
        raise SourceUnavailableDeferred("pHash transfer skipped because source is unavailable")
    if "fingerprint transfer ledger" in transfer_error:
        raise DailyTelegramTransferBudgetUnavailable(transfer_error)
    if "telegram fingerprint daily transfer" in transfer_error:
        raise DailyTelegramTransferBudgetExceeded(transfer_error)
    if "budget exhausted" in transfer_error:
        raise FingerprintBudgetExceeded(
            f"pHash job exhausted its {budget.budget}-byte transfer budget "
            f"after reserving {budget.bytes_read} bytes"
        )
    transfer_detail = f", transfer_error={str(raw_transfer_error)[:200]}" if raw_transfer_error else ""
    raise FrameDecodeFailed(
        f"ffmpeg could not extract pHash frame ({result.returncode}): "
        f"{result.stderr.decode('utf-8', errors='replace')[:400]} "
        f"(range bytes={budget.bytes_read}, requests={server.request_ranges[-8:]}{transfer_detail})"
    )


_MAX_CONSECUTIVE_SPLIT_FAILURES = 2


class _MlExtractionState:
    """Bounded per-job state for optional dual-scale ML frame extraction."""

    def __init__(self, directory: str, width: int, max_bytes: int, max_frames: int,
                 extra_samples: int = 0, keep_frames: bool = False) -> None:
        self.dir = directory
        self.width = width
        self.max_bytes = max_bytes
        self.max_frames = max_frames
        # One more sighting between two pHash positions: the 25 positions are
        # Stash's montage and cannot move, but a face seen once is not support.
        self.extra_samples = max(0, int(extra_samples))
        # Keeping the frames lets the analysis run in its own process after the
        # fingerprint is safe, instead of holding the pHash job open.
        self.keep_frames = bool(keep_frames)
        self.active = True
        self.bytes_used = 0
        self.skipped = 0
        self.error: Optional[str] = None
        # The single decode that produced two sizes can fail transiently while the
        # plain decode still works. Recover the failing frame separately, and only
        # disable split for the rest of the film after two consecutive failures
        # so one transient I/O hiccup does not double ffmpeg work for every frame.
        self.split = True
        self.split_failures = 0
        # The fixed name says which stage gave up; the detail says why, because
        # "split_fallback" alone cannot be acted on.
        self.error_detail: Optional[str] = None
        self.frames: list[dict[str, Any]] = []


# FFmpeg reports a response that ended before its frame did in these words, and
# silently produces no frame at all when the range ends exactly on a packet.
_TRUNCATED_RANGE_MARKERS = (b"ends prematurely", b"Invalid data found",
                            b"Could not find codec parameters", b"partial file")


def _apply_window_scale(server, scale: Optional[float]) -> None:
    """Widen (or lift) the range window for the next FFmpeg attempt."""
    server.range_window_scale = scale


def _window_truncated(server, seen_before: int) -> bool:
    """True when one of the responses FFmpeg read ended at its window."""
    return getattr(server, "truncated_responses", 0) > seen_before


def _wider_window_may_help(result) -> bool:
    """True when FFmpeg stopped at the end of a range response, not on a real error."""
    stderr = getattr(result, "stderr", b"") or b""
    if not stderr.strip():
        return True
    return any(marker in stderr for marker in _TRUNCATED_RANGE_MARKERS)


def _unlink_quietly(path: Optional[str]) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _extract_sample_frame(ffmpeg: str, video_url: str, timestamp: float, deadline: float,
                          budget: FingerprintBudget, server, image_module):
    for scale in FRAME_WINDOW_SCALES:
        _apply_window_scale(server, scale)
        truncated_before = getattr(server, "truncated_responses", 0)
        timeout = max(1.0, min(120.0, deadline - time.monotonic()))
        try:
            result = subprocess.run(
                [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss",
                 str(timestamp), "-seekable", "1", "-i", video_url, "-frames:v", "1", "-vf", "scale=160:-2",
                 "-f", "image2pipe", "-vcodec", "bmp", "pipe:1"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(
                f"ffmpeg timed out extracting pHash frame at {timestamp:.1f}s "
                f"after reading {budget.bytes_read} bytes"
            ) from exc
        if result.returncode == 0 and result.stdout:
            break
        if getattr(server, "transfer_error", None):
            break
        if not (_window_truncated(server, truncated_before) and _wider_window_may_help(result)):
            break
    if result.returncode != 0 or not result.stdout:
        _raise_frame_failure(server, budget, result)
    image = image_module.open(BytesIO(result.stdout)).convert("RGBA")
    if image.width != 160:
        raise RuntimeError("ffmpeg returned an unexpected pHash frame size")
    return image


def _record_ml_frame(ml_state: _MlExtractionState, ml_temp_path: str,
                     index: int, timestamp: float) -> None:
    """Commit a temporary ML frame if within byte/frame budgets, or discard it."""
    try:
        if not os.path.isfile(ml_temp_path):
            ml_state.skipped += 1
            return
        frame_bytes = os.path.getsize(ml_temp_path)
        if frame_bytes <= 0:
            _unlink_quietly(ml_temp_path)
            ml_state.skipped += 1
            return
        if (ml_state.bytes_used + frame_bytes > ml_state.max_bytes
                or len(ml_state.frames) >= ml_state.max_frames):
            _unlink_quietly(ml_temp_path)
            ml_state.skipped += 1
            logger.debug("ML frame buffer full at frame %d; skipping optional ML frame", index)
            return
        ml_state.bytes_used += frame_bytes
        ml_state.frames.append({
            "index": index,
            "timestamp": round(float(timestamp), 3),
            "path": ml_temp_path,
            "size_bytes": frame_bytes,
        })
    except Exception as exc:
        _unlink_quietly(ml_temp_path)
        ml_state.skipped += 1
        ml_state.error = type(exc).__name__


def _stderr_detail(result) -> str:
    """The last line of ffmpeg's complaint, shortened and stripped of URLs."""
    lines = [line.strip() for line in
             (result.stderr or b"").decode("utf-8", "replace").splitlines() if line.strip()]
    detail = lines[-1] if lines else f"ffmpeg exit {result.returncode}"
    detail = re.sub(r"\w+://\S+", "<url>", detail)
    return detail[:200]


def _extract_sample_frame_dual(ffmpeg: str, video_url: str, timestamp: float, deadline: float,
                               budget: FingerprintBudget, server, image_module,
                               index: int, ml_state: _MlExtractionState):
    """Extract 160px pHash BMP and optional scaled ML JPEG from a single decode."""
    ml_temp_path = os.path.join(ml_state.dir, f"frame_{index:02d}.jpg")
    _apply_window_scale(server, 1.0)
    timeout = max(1.0, min(120.0, deadline - time.monotonic()))
    filter_graph = (
        f"[0:v]split=2[v_phash][v_ml];"
        f"[v_phash]scale=160:-2[out_phash];"
        f"[v_ml]scale='min({ml_state.width},iw)':-2[out_ml]"
    )
    try:
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss",
             str(timestamp), "-seekable", "1", "-i", video_url,
             "-filter_complex", filter_graph,
             "-map", "[out_phash]", "-frames:v", "1", "-f", "image2pipe", "-vcodec", "bmp", "pipe:1",
             "-map", "[out_ml]", "-frames:v", "1", "-f", "image2", "-vcodec", "mjpeg", "-q:v", "4",
             "-y", ml_temp_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        _unlink_quietly(ml_temp_path)
        raise TimeoutError(
            f"ffmpeg timed out extracting pHash frame at {timestamp:.1f}s "
            f"after reading {budget.bytes_read} bytes"
        ) from exc
    if result.returncode != 0 or not result.stdout:
        _unlink_quietly(ml_temp_path)
        if getattr(server, "transfer_error", None):
            _raise_frame_failure(server, budget, result)
        ml_state.split_failures += 1
        ml_state.error = "split_fallback"
        ml_state.error_detail = _stderr_detail(result)
        if ml_state.split_failures >= _MAX_CONSECUTIVE_SPLIT_FAILURES:
            ml_state.split = False
            logger.warning(
                "Dual-scale ML extraction failed at frame %d (%s); disabling split for the rest of this film (%d/%d consecutive failures) and decoding separately",
                index, ml_state.error_detail, ml_state.split_failures, _MAX_CONSECUTIVE_SPLIT_FAILURES,
            )
        else:
            logger.warning(
                "Dual-scale ML extraction failed at frame %d (%s); decoding this frame separately and keeping split enabled (%d/%d consecutive failures)",
                index, ml_state.error_detail, ml_state.split_failures, _MAX_CONSECUTIVE_SPLIT_FAILURES,
            )
        # The ranges are already cached, so the separate decode costs CPU only. One
        # failed graph used to cost the film its whole analysis: 13% of attempts
        # ended as "skipped:ffmpeg_split_failed" with no face material at all.
        _extract_ml_frame_only(ffmpeg, video_url, timestamp, deadline, budget, server,
                               image_module, index, ml_state)
        return _extract_sample_frame(ffmpeg, video_url, timestamp, deadline, budget, server, image_module)
    image = image_module.open(BytesIO(result.stdout)).convert("RGBA")
    if image.width != 160:
        _unlink_quietly(ml_temp_path)
        raise RuntimeError("ffmpeg returned an unexpected pHash frame size")
    ml_state.split_failures = 0
    _record_ml_frame(ml_state, ml_temp_path, index, timestamp)
    return image


def _extract_ml_frame_only(ffmpeg: str, video_url: str, timestamp: float, deadline: float,
                           budget: FingerprintBudget, server, image_module,
                           index: int, ml_state: _MlExtractionState) -> bool:
    """Extract one extra scaled JPEG between two pHash positions.

    A second sighting of the same performer is what separates a claim from a hint,
    and the 25 pHash positions are fixed by Stash's montage. This frame costs one
    decode and no pHash work; its failure is counted and never fails the job, so a
    seek that lands badly cannot cost the fingerprint.
    """
    ml_temp_path = os.path.join(ml_state.dir, f"frame_{index:02d}x.jpg")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        ml_state.skipped += 1
        return False
    _apply_window_scale(server, 1.0)
    try:
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss",
             str(timestamp), "-seekable", "1", "-i", video_url,
             "-vf", f"scale='min({ml_state.width},iw)':-2",
             "-frames:v", "1", "-f", "image2", "-vcodec", "mjpeg", "-q:v", "4",
             "-y", ml_temp_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=max(1.0, min(120.0, remaining)), check=False,
        )
    except subprocess.TimeoutExpired:
        _unlink_quietly(ml_temp_path)
        ml_state.skipped += 1
        return False
    if result.returncode != 0 or not os.path.isfile(ml_temp_path):
        _unlink_quietly(ml_temp_path)
        ml_state.skipped += 1
        if getattr(server, "transfer_error", None):
            ml_state.active = False
            ml_state.error = "ml_extra_transfer_failed"
        return False
    _record_ml_frame(ml_state, ml_temp_path, index, round(float(timestamp), 3))
    return True


def _visual_sample(image, timestamp: float, compute_dhash: Callable) -> dict:
    gray = image.convert("L")
    histogram = gray.histogram()
    total = max(1, sum(histogram))
    entropy = -sum((count / total) * __import__("math").log2(count / total)
                   for count in histogram if count)
    return {
        "t": round(float(timestamp), 3),
        "phash": _stash_phash(image),
        "dhash": compute_dhash(image),
        "valid": __import__("statistics").pstdev(gray.getdata()) >= 12
                 and entropy >= 4,
    }


def _note_thumbnail_candidate(image, index: int, candidates: list, deps: _PhashDeps) -> None:
    try:
        if deps.is_black_image(image):
            return
        bumper_hashes = deps.get_bumper_hashes()
        if bumper_hashes and deps.is_bumper_hash(deps.compute_dhash(image), bumper_hashes, max_distance=4):
            return
        candidates.append(index)
    except Exception:
        # A failed optional quality check must not fail fingerprint generation.
        candidates.append(index)


def _collect_sample_frames(ffmpeg: str, video_url: str, server, budget: FingerprintBudget,
                           sample_times: list, deadline: float, deps: _PhashDeps,
                           include_visual_signature: bool, include_thumbnail: bool,
                           frames: list, visual_samples: list, thumbnail_candidates: list,
                           ml_state: Optional[_MlExtractionState] = None) -> None:
    # Stash samples the central 90% at 25 evenly spaced positions.
    for index in range(25):
        if time.monotonic() >= deadline:
            raise TimeoutError("Video pHash exceeded its time limit")
        timestamp = sample_times[index]
        use_dual = (
            ml_state is not None
            and ml_state.active
            and ml_state.split
            and len(ml_state.frames) < ml_state.max_frames
            and ml_state.bytes_used < ml_state.max_bytes
        )
        if use_dual:
            image = _extract_sample_frame_dual(
                ffmpeg, video_url, timestamp, deadline, budget, server, deps.Image, index, ml_state,
            )
        else:
            if ml_state is not None and ml_state.active:
                if ml_state.split:
                    # Not splitting for another reason: the buffer or the budget is
                    # full, so this frame is genuinely not kept.
                    ml_state.skipped += 1
            image = _extract_sample_frame(ffmpeg, video_url, timestamp, deadline, budget, server,
                                          deps.Image)
            if ml_state is not None and ml_state.active and not ml_state.split:
                # Two consecutive split failures disabled dual-scale for this film:
                # keep the ML frame from its own decode without losing face material.
                _extract_ml_frame_only(ffmpeg, video_url, timestamp, deadline, budget, server,
                                       deps.Image, index, ml_state)
        frames.append(image)
        if include_visual_signature:
            visual_samples.append(_visual_sample(image, timestamp, deps.compute_dhash))
        if include_thumbnail:
            _note_thumbnail_candidate(image, index, thumbnail_candidates, deps)
        if (ml_state is not None and ml_state.active and ml_state.extra_samples > 0
                and index + 1 < len(sample_times)
                and len(ml_state.frames) < ml_state.max_frames
                and ml_state.bytes_used < ml_state.max_bytes):
            midpoint = (timestamp + sample_times[index + 1]) / 2.0
            _extract_ml_frame_only(ffmpeg, video_url, midpoint, deadline, budget, server,
                                   deps.Image, index, ml_state)
    _apply_window_scale(server, 1.0)


def _render_thumbnail_candidate(ffmpeg: str, video_url: str, timestamp: float,
                                deadline: float, image_module) -> Optional[bytes]:
    """Render one JPEG poster candidate. Returns None when the frame is unusable."""
    thumbnail_timeout = max(1.0, min(120.0, deadline - time.monotonic()))
    thumb = subprocess.run(
        [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss",
         str(timestamp), "-seekable", "1", "-i", video_url, "-frames:v", "1",
         "-vf", "scale='min(640,iw)':-2", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=thumbnail_timeout, check=False,
    )
    if thumb.returncode != 0 or not thumb.stdout or len(thumb.stdout) > 2_000_000:
        return None
    with image_module.open(BytesIO(thumb.stdout)) as thumbnail:
        thumbnail = thumbnail.convert("RGB")
        if not (320 <= thumbnail.width <= 1280) or not (1 <= thumbnail.height <= 2048):
            return None
        output = BytesIO()
        thumbnail.save(output, format="JPEG", quality=84, optimize=True)
        candidate_bytes = output.getvalue()
    if len(candidate_bytes) > 1_500_000:
        return None
    return candidate_bytes


def _select_thumbnail(ffmpeg: str, video_url: str, sample_times: list, candidates: list,
                      deadline: float, deps: _PhashDeps) -> Optional[bytes]:
    # Prefer the central frame, then nearby samples; avoid black frames and
    # known studio bumpers before persisting a fallback poster.
    candidates.sort(key=lambda index: (abs(index - 12), index))
    bumper_hashes = deps.get_bumper_hashes()
    for index in candidates:
        candidate_bytes = _render_thumbnail_candidate(
            ffmpeg, video_url, sample_times[index], deadline, deps.Image)
        if candidate_bytes is None:
            continue
        if deps.valid_thumbnail_bytes(candidate_bytes, "phash://frame", bumper_hashes,
                                      minimum_size=(180, 320)):
            return candidate_bytes
    return None


def _phash_result(sprite, budget: FingerprintBudget, duration: int, visual_samples: list,
                  thumbnail_bytes: Optional[bytes], include_thumbnail: bool,
                  include_visual_signature: bool) -> tuple:
    result = (_stash_phash(sprite), budget.bytes_read)
    if include_visual_signature:
        signature = {"algorithm": "visual-sequence-v1", "duration": float(duration), "samples": visual_samples}
        visual_sheet = BytesIO()
        sprite.convert("RGB").save(visual_sheet, format="JPEG", quality=62, optimize=True)
        sheet_bytes = visual_sheet.getvalue()
        if len(sheet_bytes) > 1_000_000:
            raise RuntimeError("visual contact sheet exceeded its storage limit")
        return (*result, thumbnail_bytes, signature, sheet_bytes) if include_thumbnail else (*result, signature, sheet_bytes)
    return (*result, thumbnail_bytes) if include_thumbnail else result


def _prepare_ml_state(
    ml_frames_dir: Optional[str],
    ml_frame_width: int,
    ml_max_bytes: int,
    ml_max_frames: int,
    ml_extra_samples: int = 0,
    ml_keep_frames: bool = False,
) -> Optional[_MlExtractionState]:
    if not ml_frames_dir:
        return None
    os.makedirs(ml_frames_dir, mode=0o700, exist_ok=True)
    if ml_keep_frames:
        # The caller keeps this directory and hands it to the analysis process, so
        # the frames go straight into it: a manifest one level down would be lost.
        job_ml_dir = ml_frames_dir
    else:
        job_ml_dir = tempfile.mkdtemp(prefix="ml-frames-", dir=ml_frames_dir)
        with _ACTIVE_ML_DIRS_LOCK:
            _ACTIVE_ML_DIRS.add(job_ml_dir)
    return _MlExtractionState(
        directory=job_ml_dir,
        width=max(MIN_ML_FRAME_WIDTH, min(MAX_ML_FRAME_WIDTH, int(ml_frame_width))),
        max_bytes=max(0, int(ml_max_bytes)),
        max_frames=max(0, min(MAX_ML_FRAMES, int(ml_max_frames))),
        extra_samples=max(0, min(MAX_ML_EXTRA_SAMPLES, int(ml_extra_samples))),
        keep_frames=bool(ml_keep_frames),
    )


def ml_frame_manifest_path(directory: str) -> str:
    """Where a kept frame directory lists its frames for the process that reads them."""
    return os.path.join(directory, "manifest.json")


def _write_ml_manifest(ml_state: _MlExtractionState) -> None:
    """List the kept frames so an analysis process can pick them up by path."""
    manifest = {
        "frames": [{"path": frame["path"], "timestamp": frame["timestamp"]}
                   for frame in ml_state.frames if os.path.isfile(str(frame["path"]))],
        "width": ml_state.width,
        "skipped": ml_state.skipped,
    }
    try:
        with open(ml_frame_manifest_path(ml_state.dir), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
    except OSError:
        logger.warning("Could not write the ML frame manifest")


def _cleanup_ml_state(ml_state: Optional[_MlExtractionState]) -> None:
    if ml_state is None:
        return
    with _ACTIVE_ML_DIRS_LOCK:
        _ACTIVE_ML_DIRS.discard(ml_state.dir)
    if ml_state.keep_frames:
        _write_ml_manifest(ml_state)
        return
    shutil.rmtree(ml_state.dir, ignore_errors=True)


def ml_hook_timeout_seconds() -> Optional[float]:
    """Hard cap for the ML callback, a backstop behind its own per-frame deadline.

    The callback already stops between frames when it runs out of budget; this
    guards the case where a single detector call never returns. ``None`` means no
    cap.
    """
    raw = os.environ.get("PHASH_FACE_SHADOW_TIMEOUT_SECONDS")
    try:
        value = float(raw) if raw is not None else 60.0
    except (TypeError, ValueError):
        value = 60.0
    if value <= 0:
        return None
    # Slack for a detector call that is already in flight to return; the callback
    # itself stops between frames at its own deadline.
    return min(value, 600.0) + 5.0


class _MlHookTimeout(RuntimeError):
    """The optional ML callback did not return inside its wall-clock budget."""


def _call_with_timeout(callback: Callable[..., Any], payload: Any,
                       timeout_seconds: Optional[float]) -> Any:
    """Run ``callback`` and give up waiting after ``timeout_seconds``.

    A detector wedged inside a native call cannot be interrupted from Python, so
    the callback runs in a daemon thread: the pHash result does not wait for it,
    and the thread dies with the child process that is about to exit anyway.
    """
    if timeout_seconds is None:
        return callback(payload)
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = callback(payload)
        except BaseException as exc:  # re-raised in the caller
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout_seconds)
    if thread.is_alive():
        raise _MlHookTimeout(f"ML callback exceeded {timeout_seconds:.0f}s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


def _run_ml_hooks(
    ml_state: Optional[_MlExtractionState],
    ml_frame_callback: Optional[Callable[[list[dict[str, Any]]], Any]],
    ml_stats_sink: Optional[Callable[[dict[str, Any]], None]],
) -> None:
    if ml_state is None:
        return
    if ml_frame_callback is not None and ml_state.frames:
        try:
            _call_with_timeout(ml_frame_callback, list(ml_state.frames),
                               ml_hook_timeout_seconds())
        except _MlHookTimeout:
            ml_state.error = "MlTimeout"
            logger.warning(
                "Optional ML frame analysis exceeded its budget; continuing pHash"
            )
        except Exception as exc:
            ml_state.error = type(exc).__name__
            logger.warning(
                "Optional ML frame analysis failed (%s); continuing pHash",
                type(exc).__name__,
            )
    if ml_stats_sink is not None:
        try:
            ml_stats_sink({
                "frames": len(ml_state.frames),
                # The analysis queue counts written frames by this name; the count
                # above stays for existing callers.
                "frames_written": len(ml_state.frames),
                "bytes": ml_state.bytes_used,
                "skipped": ml_state.skipped,
                "width": ml_state.width,
                "error": ml_state.error,
                "error_detail": ml_state.error_detail,
            })
        except Exception:
            logger.debug("Ignored exception in ml_stats_sink", exc_info=True)


def telegram_phash(video_id: str, duration: int, *, byte_budget: int = DEFAULT_BYTE_BUDGET,
                   timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
                   resolver_url: Optional[str] = None,
                   max_bytes_per_second: Optional[int | Callable[[], int]] = None,
                   allow_rate_above_configured: bool = False,
                   cache_dir: Optional[str] = None, cache_id: Optional[str] = None,
                   include_thumbnail: bool = False,
                   include_visual_signature: bool = False,
                   thumbnail_only: bool = False,
                   size_sink: Optional[Callable[[int], None]] = None,
                   variant: Optional[str] = "auto",
                   ml_frames_dir: Optional[str] = None,
                   ml_frame_width: int = DEFAULT_ML_FRAME_WIDTH,
                   ml_max_bytes: int = DEFAULT_ML_MAX_BYTES,
                   ml_max_frames: int = DEFAULT_ML_MAX_FRAMES,
                   ml_extra_samples: int = 0,
                   ml_keep_frames: bool = False,
                   ml_frame_callback: Optional[Callable[[list[dict[str, Any]]], Any]] = None,
                   ml_stats_sink: Optional[Callable[[dict[str, Any]], None]] = None):
    """Generate the Stash video pHash using a strict cumulative range budget.

    FFmpeg seeks separately to the 25 frames in Stash's 5x5 montage. Its HTTP
    input is a loopback range server, which proxies bounded 128 KiB Telegram
    requests through the resolver and persists a per-job transfer ledger.

    ``size_sink`` receives the total file size learned from Content-Length; a
    sink failure must never abort hashing.
    When ``ml_frames_dir`` is provided (and ``thumbnail_only`` is False),
    each decoded frame is split before scaling to also write a bounded
    JPEG for optional ML analysis into a temporary per-job directory that is
    always cleaned up on completion, error, or termination.
    """
    if duration <= 0:
        raise ValueError("A known video duration is required for pHash")
    try:
        deps = _load_phash_dependencies()
    except ImportError as exc:
        raise RuntimeError(f"Pillow is required for pHash generation: {exc}") from exc
    ffmpeg = deps.shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for pHash generation")

    api_base = _phash_api_base(resolver_url)
    chosen_variant, original_size = _choose_phash_variant(video_id, variant, api_base)

    budget = FingerprintBudget(
        video_id,
        budget=byte_budget,
        resolver_url=resolver_url,
        max_bytes_per_second=max_bytes_per_second,
        allow_rate_above_configured=allow_rate_above_configured,
        cache_dir=cache_dir,
        cache_id=cache_id,
        variant=chosen_variant,
    )
    budget.load_size()
    _emit_phash_size(size_sink, chosen_variant, original_size, budget.total_size)
    ml_state = (
        None if thumbnail_only
        else _prepare_ml_state(ml_frames_dir, ml_frame_width, ml_max_bytes, ml_max_frames,
                               ml_extra_samples, ml_keep_frames)
    )
    installed_sigterm = False
    previous_sigterm = None
    if ml_state is not None and threading.current_thread() is threading.main_thread():
        current_handler = signal.getsignal(signal.SIGTERM)
        if current_handler == signal.SIG_DFL:
            previous_sigterm = current_handler

            def _handle_ml_sigterm(_signum, _frame) -> None:
                cleanup_active_ml_dirs()
                raise SystemExit(128 + signal.SIGTERM)

            signal.signal(signal.SIGTERM, _handle_ml_sigterm)
            installed_sigterm = True

    server, thread = _start_range_server(budget, duration)
    deadline = time.monotonic() + max(1, int(timeout_seconds))
    frames = []
    visual_samples = []
    thumbnail_candidates = []
    sample_times = _stash_sample_times(duration)
    try:
        video_url = f"http://127.0.0.1:{server.server_address[1]}/video.mp4"
        _collect_sample_frames(ffmpeg, video_url, server, budget, sample_times, deadline, deps,
                               include_visual_signature, include_thumbnail,
                               frames, visual_samples, thumbnail_candidates,
                               ml_state=ml_state)
        _run_ml_hooks(ml_state, ml_frame_callback, ml_stats_sink)
        thumbnail_bytes = None
        if include_thumbnail:
            thumbnail_bytes = _select_thumbnail(ffmpeg, video_url, sample_times,
                                                thumbnail_candidates, deadline, deps)

        if thumbnail_only:
            budget.close_probe("done")
            return None, budget.bytes_read, thumbnail_bytes
        sprite = deps.combine_images(frames)
        budget.close_probe("done")
        return _phash_result(sprite, budget, duration, visual_samples, thumbnail_bytes,
                             include_thumbnail, include_visual_signature)
    finally:
        _cleanup_ml_state(ml_state)
        if installed_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        budget.close_probe("ended")
        emit_sync_transfer_record()
        budget.release_cache_pin()


def _extract_verification_frame(ffmpeg: str, video_url: str, timestamp: float,
                                timeout: float, server):
    """One grayscale 160x90 frame, widening the range window if a response ended early."""
    for scale in FRAME_WINDOW_SCALES:
        _apply_window_scale(server, scale)
        truncated_before = getattr(server, "truncated_responses", 0)
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss",
             f"{float(timestamp):.3f}", "-seekable", "1", "-i", video_url,
             "-frames:v", "1", "-vf", "scale=160:90,format=gray", "-pix_fmt", "gray",
             "-f", "rawvideo", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
        )
        if len(result.stdout) == 160 * 90 or getattr(server, "transfer_error", None):
            return result
        if not (_window_truncated(server, truncated_before) and _wider_window_may_help(result)):
            return result
    return result


def telegram_frame_samples(video_id: str, timestamps: list[float], *,
                          byte_budget: int = DEFAULT_BYTE_BUDGET,
                          timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
                          resolver_url: Optional[str] = None,
                          cache_dir: Optional[str] = None,
                          cache_id: Optional[str] = None) -> list[bytes]:
    """Extract bounded grayscale 160x90 frames at caller-selected timestamps."""
    import shutil
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for visual verification")
    if not timestamps or len(timestamps) > 256 or any(float(t) < 0 for t in timestamps):
        raise ValueError("Invalid visual verification timestamps")
    budget = FingerprintBudget(video_id, budget=byte_budget, resolver_url=resolver_url,
                               cache_dir=cache_dir, cache_id=cache_id, variant=None)
    budget.load_size()
    server, thread = _start_range_server(budget, max(timestamps) if timestamps else None)
    deadline = time.monotonic() + max(1, int(timeout_seconds))
    output = []
    try:
        video_url = f"http://127.0.0.1:{server.server_address[1]}/video.mp4"
        for timestamp in timestamps:
            if time.monotonic() >= deadline:
                raise TimeoutError("Visual verification exceeded its time limit")
            remaining = max(1.0, min(90.0, deadline - time.monotonic()))
            result = _extract_verification_frame(ffmpeg, video_url, timestamp, remaining, server)
            if result.returncode or len(result.stdout) != 160 * 90:
                detail = str(getattr(server, "transfer_error", "") or "")
                if "budget exhausted" in detail.lower():
                    raise FingerprintBudgetExceeded("Visual verification byte budget exhausted")
                raise FrameDecodeFailed(f"Could not extract visual verification frame at {timestamp:.3f}s")
            output.append(result.stdout)
        budget.close_probe("done")
        return output
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        budget.close_probe("ended")
        emit_sync_transfer_record()
        budget.release_cache_pin()
