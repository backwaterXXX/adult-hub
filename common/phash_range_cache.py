"""Expiry and byte cap for the range caches the fingerprint workers fill.

Every cache directory is named after a hash of the job and the video, and the
client that creates it writes a ``usage.json`` ledger with the charge of the day.
A directory with a readable ledger expires on the short TTL. A directory without
one used to live forever, which is how the cache reached gigabytes of ranges for
jobs whose ledger was written by an older build; the fallback is the directory
mtime with a much longer grace, so a job that is still filling its directory is
safe and abandoned directories still go away.

Age alone does not bound the sum: a day of background transfer can be several
gigabytes and the disk it lands on is not unlimited, so ``purge_over_byte_budget``
drops the least recently used range blocks once the cache passes a configured
total. Blocks belonging to a live client are never chosen: the client pins its
entry with an advisory lock that the kernel drops when the process dies, and any
block written moments ago counts as pinned too, so an active transfer keeps the
bytes it is about to read.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import time
from typing import NamedTuple

DEFAULT_TTL_SECONDS = 24 * 60 * 60
LEGACY_GRACE_SECONDS = 7 * 24 * 60 * 60
IDENTITY_LENGTH = 64
LEDGER_NAME = "usage.json"
LEASE_DIR_NAME = ".leases"
LEASE_SUFFIX = ".lease"
BLOCK_SUFFIX = ".range"
ENV_MAX_TOTAL_BYTES = "PHASH_RANGE_CACHE_MAX_BYTES"
# Evict down to this fraction of the cap, so the next blocks do not need a pass
# per megabyte written.
LOW_WATER_RATIO = 0.9
# A block younger than this belongs to a client that is still working, whatever
# its ledger says. Longer than any single range fetch, shorter than the TTL.
ACTIVE_FLOOR_SECONDS = 300.0


class Eviction(NamedTuple):
    """One byte-budget pass: what was removed, what is left and what blocked it."""

    removed: int
    bytes_used: int
    pinned_bytes: int
    cap: int

    @property
    def over_cap(self) -> bool:
        return self.cap > 0 and self.bytes_used > self.cap


NO_EVICTION = Eviction(0, 0, 0, 0)


class _Entry(NamedTuple):
    """One cache directory: bytes held, blocks that may be dropped, and whether it is pinned."""

    bytes_used: int
    pinned: bool
    blocks: list[tuple[float, str, int]]


def configured_byte_cap() -> int:
    """The aggregate cap from PHASH_RANGE_CACHE_MAX_BYTES; zero or unset means no cap."""
    raw = os.environ.get(ENV_MAX_TOTAL_BYTES)
    if raw is None:
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, value)


def acquire_pin(directory: str) -> int | None:
    """Pin one cache entry for as long as the returned descriptor stays open.

    The lock lives in a sibling ``.leases`` directory, never inside the entry, so the
    entry keeps holding only cache data. None is returned when the entry cannot be
    pinned, which must not stop the client: the byte budget still treats its freshly
    written blocks as pinned.
    """
    handle = None
    try:
        lease = _lease_file(directory)
        os.makedirs(os.path.dirname(lease), mode=0o700, exist_ok=True)
        handle = os.open(lease, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        if handle is not None:
            _close_quietly(handle)
        return None
    return handle


def release_pin(handle: int | None) -> None:
    """Drop a pin; closing the descriptor is what releases the lock."""
    if handle is not None:
        _close_quietly(handle)


def _lease_file(directory: str) -> str:
    """The pin file of one entry, named after the entry next to it."""
    root, identity = os.path.split(directory.rstrip(os.sep))
    return os.path.join(root, LEASE_DIR_NAME, identity + LEASE_SUFFIX)


def _close_quietly(handle: int) -> None:
    try:
        os.close(handle)
    except OSError:
        pass


def _pinned_by_client(directory: str) -> bool:
    """Whether a live process holds this entry; an unusable pin counts as pinned."""
    return _held(_lease_file(directory))


def _held(path: str) -> bool:
    """Whether this exact path is locked; a path that does not exist is free."""
    try:
        handle = os.open(path, os.O_RDWR)
    except OSError as exc:
        return exc.errno != errno.ENOENT
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        _close_quietly(handle)
    return False


def _ledger_timestamp(path: str) -> float | None:
    """Return the ledger's ``updated_at``, or None when there is no usable ledger."""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        updated_at = data["updated_at"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return updated_at if type(updated_at) in (int, float) else None


def _directory_age(entry: os.DirEntry, now: float) -> float:
    """Age of a directory by its mtime; a stat failure counts as freshly written."""
    try:
        return now - entry.stat(follow_symlinks=False).st_mtime
    except OSError:
        return 0.0


def purge_expired(
    cache_dir: str,
    *,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    legacy_grace_seconds: int = LEGACY_GRACE_SECONDS,
    now: float | None = None,
) -> int:
    """Remove the range caches past their TTL and return how many went away."""
    now = time.time() if now is None else now
    try:
        entries = os.scandir(cache_dir)
    except FileNotFoundError:
        return 0
    removed = 0
    with entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False) or len(entry.name) != IDENTITY_LENGTH:
                continue
            updated_at = _ledger_timestamp(os.path.join(entry.path, LEDGER_NAME))
            if updated_at is None:
                if _directory_age(entry, now) < legacy_grace_seconds:
                    continue
            elif now - updated_at < ttl_seconds:
                continue
            if _pinned_by_client(entry.path):
                continue
            try:
                shutil.rmtree(entry.path)
            except OSError:
                continue
            removed += 1
    _prune_orphan_leases(cache_dir)
    return removed


def _prune_orphan_leases(cache_dir: str) -> None:
    """Drop pin files whose entry is gone, so expiring a cache leaves no bytes behind."""
    try:
        leases = os.scandir(os.path.join(cache_dir, LEASE_DIR_NAME))
    except OSError:
        return
    with leases:
        for lease in leases:
            if not lease.name.endswith(LEASE_SUFFIX):
                continue
            if os.path.isdir(os.path.join(cache_dir, lease.name[:-len(LEASE_SUFFIX)])):
                continue
            try:
                if _held(lease.path):
                    continue
                os.unlink(lease.path)
            except OSError:
                continue


def _entry_usage(directory: str) -> tuple[int, list[tuple[float, str, int]], float]:
    """Bytes held by one entry, its removable blocks and the newest block it holds.

    Blocks are ``(mtime, path, size)``. A temporary write in progress is counted but
    not offered: it is another thread's unpublished bytes. The ledger is counted but
    never read for recency here, because its own mtime is not the signal the client
    writes - its ``updated_at`` field is, and the caller folds that in.
    """
    bytes_used = 0
    blocks: list[tuple[float, str, int]] = []
    last_use = 0.0
    try:
        children = os.scandir(directory)
    except OSError:
        return 0, [], 0.0
    with children:
        for child in children:
            try:
                if child.is_symlink() or not child.is_file(follow_symlinks=False):
                    continue
                stat = child.stat(follow_symlinks=False)
            except OSError:
                continue
            bytes_used += stat.st_size
            if child.name.endswith(BLOCK_SUFFIX):
                blocks.append((stat.st_mtime, child.path, stat.st_size))
                last_use = max(last_use, stat.st_mtime)
    return bytes_used, blocks, last_use


def _scan(cache_dir: str, *, now: float, active_floor_seconds: float) -> tuple[list[_Entry], int]:
    """Every cache entry with its bytes, its removable blocks and whether it is pinned."""
    entries: list[_Entry] = []
    try:
        top = os.scandir(cache_dir)
    except FileNotFoundError:
        return entries, 0
    with top:
        for entry in top:
            if len(entry.name) != IDENTITY_LENGTH:
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                directory_mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            bytes_used, blocks, last_use = _entry_usage(entry.path)
            ledger = _ledger_timestamp(os.path.join(entry.path, LEDGER_NAME))
            last_use = max(last_use, ledger if ledger is not None else directory_mtime)
            fresh = active_floor_seconds > 0 and now - last_use < active_floor_seconds
            pinned = bool(blocks) and (_pinned_by_client(entry.path) or fresh)
            entries.append(_Entry(bytes_used, pinned, blocks))
    return entries, sum(entry.bytes_used for entry in entries)


def usage_bytes(cache_dir: str) -> int:
    """Total bytes the range cache holds in its entries, for health and for tests."""
    return _scan(cache_dir, now=time.time(), active_floor_seconds=0.0)[1]


def purge_over_byte_budget(
    cache_dir: str,
    max_total_bytes: int,
    *,
    low_water_ratio: float = LOW_WATER_RATIO,
    active_floor_seconds: float = ACTIVE_FLOOR_SECONDS,
    now: float | None = None,
) -> Eviction:
    """Drop least recently used range blocks until the cache fits the aggregate cap.

    A cap of zero or less disables the limit, which is the behaviour every
    deployment had before it existed. Entries a live client pinned, and any entry
    whose newest block is younger than ``active_floor_seconds`` (0 drops that rule
    and keeps only the live pins), are left alone, so the pass never takes bytes
    from a transfer that is still running. If nothing else can go the result
    reports the surplus instead of evicting into it: the caller decides whether to
    stop adding more.
    """
    if max_total_bytes <= 0:
        return NO_EVICTION
    now = time.time() if now is None else now
    ratio = low_water_ratio if 0.0 < low_water_ratio <= 1.0 else LOW_WATER_RATIO
    entries, bytes_used = _scan(cache_dir, now=now, active_floor_seconds=active_floor_seconds)
    if bytes_used <= max_total_bytes:
        return Eviction(0, bytes_used, _pinned_bytes(entries), max_total_bytes)
    target = int(max_total_bytes * ratio)
    removed = 0
    for _mtime, path, size in sorted(
            (block for entry in entries if not entry.pinned for block in entry.blocks),
            key=lambda block: (block[0], block[1])):
        if bytes_used <= target:
            break
        try:
            os.unlink(path)
        except OSError:
            continue
        bytes_used -= size
        removed += 1
    return Eviction(removed, bytes_used, _pinned_bytes(entries), max_total_bytes)


def _pinned_bytes(entries: list[_Entry]) -> int:
    return sum(entry.bytes_used for entry in entries if entry.pinned)
