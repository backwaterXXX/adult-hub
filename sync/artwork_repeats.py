"""Keep the artwork bumper cache in step with the library.

Telegram channels attach branded start screens as the video preview, so whole
channels end up sharing one poster that is not a frame of any film. The artwork
schedule already regenerates items whose artwork matches a known bumper, but that
cache only grew when an operator ran ``tools/clean_black_artwork.py``, so the
repeated posters stayed in the library.

This module rescans the library, hashes every poster, and folds the hashes that
repeat across ``min_count`` items into the same cache. The next scheduled
artwork batch then regenerates those items from the film itself.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import time
from pathlib import Path
from typing import Optional

from common.image_utils import (
    compute_content_dhash,
    find_bumper_clusters,
    load_bumper_hashes,
    resolve_bumper_cache_path,
    save_bumper_hashes,
)

logger = logging.getLogger(__name__)

# Same defaults as the operator tool: a poster has to repeat in a handful of
# items before it is a channel start screen rather than a similar scene.
REPEATED_ARTWORK_MIN_COUNT = 5
REPEATED_ARTWORK_MAX_DISTANCE = 4
# Clustering compares every distinct hash with every other one, so it runs once a
# day at most. A library that changed in between is rescanned whatever the clock.
REPEAT_REFRESH_INTERVAL_SECONDS = 24 * 3600
HASH_CACHE_FILENAME = "artwork-dhashes.json"
HASH_CACHE_VERSION = 2


def hash_cache_path(bumper_cache: Optional[Path] = None) -> Path:
    """Return the per-file hash cache next to the bumper cache."""
    explicit = os.getenv("ARTWORK_HASH_CACHE_FILE")
    if explicit:
        return Path(explicit)
    target = bumper_cache or resolve_bumper_cache_path(for_write=True)
    parent = target.parent if target else Path("data/cache")
    return parent / HASH_CACHE_FILENAME


def min_count_from_env() -> int:
    """Return the repeat threshold, honouring an operator override."""
    raw = os.getenv("ARTWORK_REPEAT_MIN_COUNT")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return REPEATED_ARTWORK_MIN_COUNT
    return value if value >= 2 else REPEATED_ARTWORK_MIN_COUNT


def scan_artwork_hashes(media_dir: Path, cache_path: Path, *,
                        entries: Optional[dict] = None,
                        known_files: Optional[dict] = None) -> tuple[dict[str, str], int]:
    """Return ``{file name: dHash}`` plus how many posters had to be hashed.

    Hashes are cached per file, so a steady library only pays for the posters
    that arrived since the previous scan.
    """
    media_dir = Path(media_dir)
    cached = known_files if known_files is not None else _load_hash_cache(cache_path)["files"]
    library = entries if entries is not None else _library_entries(media_dir)
    hashes: dict[str, str] = {}
    computed = 0
    for name, (mtime_ns, size) in library.items():
        cached_hash = _cached_hash(cached.get(name), mtime_ns, size)
        if cached_hash:
            hashes[name] = cached_hash
            continue
        try:
            hashes[name] = compute_content_dhash(media_dir / name)
            computed += 1
        except Exception:
            logger.debug("Could not hash artwork %s", name, exc_info=True)
    return hashes, computed


def repeated_artwork_hashes(hashes: dict[str, str], *, min_count: int,
                            max_distance: int = REPEATED_ARTWORK_MAX_DISTANCE) -> set[str]:
    """Return every hash that belongs to a cluster of repeated posters."""
    clusters = find_bumper_clusters(hashes, max_distance=max_distance, min_count=min_count)
    return cluster_hashes(clusters)


def cluster_hashes(clusters: list) -> set[str]:
    """Return the distinct hashes covered by the given clusters."""
    repeated: set[str] = set()
    for cluster in clusters:
        values = cluster.get("hashes") or set()
        if isinstance(values, str):
            repeated.add(values.lower())
        else:
            repeated.update(str(value).lower() for value in values)
    return repeated


def refresh_repeated_artwork(media_dir: Path, *, min_count: Optional[int] = None,
                             max_distance: int = REPEATED_ARTWORK_MAX_DISTANCE,
                             force: bool = False, now: Optional[float] = None) -> dict:
    """Fold repeated posters into the bumper cache and report what changed."""
    media_dir = Path(media_dir)
    if not media_dir.is_dir():
        return {"skipped": True, "reason": "media directory is missing", "scanned": 0,
                "hashed": 0, "reused": 0, "clusters": 0, "hashes": 0, "known": 0,
                "updated": False}
    threshold = min_count_from_env() if min_count is None else min_count
    bumper_cache = resolve_bumper_cache_path(for_write=True)
    cache_path = hash_cache_path(bumper_cache)
    cache = _load_hash_cache(cache_path)
    entries = _library_entries(media_dir)
    signature = _library_signature(entries)
    moment = time.time() if now is None else float(now)
    if not force and _is_fresh(cache, signature, moment):
        return {"skipped": True, "reason": "library unchanged", "scanned": len(entries),
                "hashed": 0, "reused": len(entries), "clusters": int(cache.get("clusters") or 0),
                "hashes": int(cache.get("repeated") or 0),
                "known": len(load_bumper_hashes(bumper_cache)) if bumper_cache else 0,
                "updated": False}

    hashes, computed = scan_artwork_hashes(media_dir, cache_path, entries=entries,
                                           known_files=cache["files"])
    clusters = find_bumper_clusters(hashes, max_distance=max_distance, min_count=threshold)
    repeated = cluster_hashes(clusters)
    known, updated = _merge_bumper_cache(bumper_cache, repeated, min_count=threshold,
                                         max_distance=max_distance, clusters=len(clusters))
    _write_hash_cache(cache_path, entries, hashes, signature, moment,
                      clusters=len(clusters), repeated=len(repeated))
    return {"skipped": False, "reason": "", "scanned": len(entries), "hashed": computed,
            "reused": len(hashes) - computed, "clusters": len(clusters),
            "hashes": len(repeated), "known": known, "updated": updated}


def _library_entries(media_dir: Path) -> dict[str, tuple[int, int]]:
    """Return ``{name: (mtime_ns, size)}`` for every regular poster in the library."""
    entries: dict[str, tuple[int, int]] = {}
    for path in sorted(Path(media_dir).glob("*.jpg")):
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            continue
        entries[path.name] = (info.st_mtime_ns, info.st_size)
    return entries


def _library_signature(entries: dict[str, tuple[int, int]]) -> str:
    """Return a digest that changes whenever a poster is added, replaced, or removed."""
    digest = hashlib.sha256()
    for name, (mtime_ns, size) in sorted(entries.items()):
        digest.update(f"{name}\0{mtime_ns}\0{size}\n".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def _cached_hash(entry: object, mtime_ns: int, size: int) -> str:
    """Return the cached hash for an unchanged file, or an empty string."""
    if not isinstance(entry, list) or len(entry) != 3:
        return ""
    cached_mtime, cached_size, cached_hash = entry
    if cached_mtime != mtime_ns or cached_size != size or not isinstance(cached_hash, str):
        return ""
    return cached_hash


def _is_fresh(cache: dict, signature: str, moment: float) -> bool:
    """True when the cached clustering still describes this library and is recent."""
    if cache.get("signature") != signature:
        return False
    try:
        refreshed_at = float(cache.get("refreshed_at") or 0)
    except (TypeError, ValueError):
        return False
    return moment - refreshed_at < REPEAT_REFRESH_INTERVAL_SECONDS


def _load_hash_cache(cache_path: Path) -> dict:
    """Return the parsed hash cache, or an empty cache when it is absent or broken."""
    fallback = {"version": HASH_CACHE_VERSION, "signature": "", "refreshed_at": 0.0,
                "files": {}, "clusters": 0, "repeated": 0}
    try:
        payload = json.loads(Path(cache_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback
    if not isinstance(payload, dict):
        return fallback
    try:
        version = int(payload.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    if version != HASH_CACHE_VERSION:
        # Hashes computed under another contract cannot be compared with these ones
        # and cannot be told apart from them afterwards, so the library is rehashed.
        return fallback
    files = payload.get("files")
    fallback.update({key: value for key, value in payload.items() if key != "files"})
    fallback["files"] = files if isinstance(files, dict) else {}
    return fallback


def _write_hash_cache(cache_path: Path, entries: dict[str, tuple[int, int]],
                      hashes: dict[str, str], signature: str, moment: float, *,
                      clusters: int, repeated: int) -> None:
    """Store the current per-file hashes so the next scan only reads new posters."""
    payload = {
        "version": HASH_CACHE_VERSION,
        "signature": signature,
        "refreshed_at": moment,
        "clusters": clusters,
        "repeated": repeated,
        "files": {
            name: [mtime_ns, size, hashes.get(name, "")]
            for name, (mtime_ns, size) in entries.items()
        },
    }
    try:
        path = Path(cache_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        try:
            os.chmod(temporary, 0o644)
        except OSError:
            logger.debug("Could not make %s readable", path, exc_info=True)
        temporary.replace(path)
    except OSError:
        logger.warning("Could not write the artwork hash cache to %s", cache_path, exc_info=True)


def _merge_bumper_cache(cache_path: Optional[Path], repeated: set[str], *, min_count: int,
                        max_distance: int, clusters: int) -> tuple[int, bool]:
    """Add the repeated hashes to the bumper cache, keeping the ones already there."""
    if cache_path is None:
        return 0, False
    existing = load_bumper_hashes(cache_path)
    merged = {f"{value:016x}" for value in existing} | {value.lower() for value in repeated}
    if merged == {f"{value:016x}" for value in existing}:
        return len(merged), False
    metadata = _bumper_metadata(cache_path)
    metadata.update({"source": "artwork_repeats", "threshold": min_count,
                     "max_distance": max_distance, "clusters": clusters})
    save_bumper_hashes(cache_path, merged, metadata=metadata)
    logger.info("Artwork repeats: %s repeated poster(s) in %s cluster(s) added to the bumper cache",
                len(repeated), clusters)
    return len(merged), True


def _bumper_metadata(cache_path: Path) -> dict:
    """Return the informational keys already stored beside the cached hashes."""
    try:
        payload = json.loads(Path(cache_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {key: value for key, value in payload.items()
            if key not in {"dhashes", "count", "updated_at"}}
