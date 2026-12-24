"""Opt-in, bounded measurement of repeated upstream range fetches (Etap 3A / T1).

The gateway in ``sync/video_fingerprints.py`` is the one layer that knows both
the byte range a background job asked the resolver for and the number of bytes
that actually arrived, so this recorder hooks there. Events go to one small
JSONL file per process under the range-cache (or ``RANGE_PROBE_DIR``); an
offline report compares half-open ``[start, end)`` intervals per material,
variant and window, and separates the four cost layers (budget reservations,
local cache reads, inter-service HTTP bytes, provider bytes) without ever
summing the same bytes across layers.

Measurement is disabled unless ``RANGE_PROBE_ENABLED`` is set, is size-capped
on disk, and every entry point swallows its own failures: a broken probe must
never stop playback or synchronization. Events carry no raw ids, URLs, tokens
or names - material and task identity are salted truncated hashes - and a
material identity is only "confirmed" once the resolver reported a file size,
so unknown versions are never merged with known ones. Provider (Telegram)
bytes are not observable from this layer and are deliberately not attributed.
"""

from __future__ import annotations

import atexit
import glob
import hashlib
import json
import os
import threading
import time
import uuid
from typing import Iterable, Iterator, Optional

EVENT_VERSION = 1
IDENTITY_SALT = "range-probe-v1"
UNKNOWN_SIZE = -1

ENV_ENABLED = "RANGE_PROBE_ENABLED"
ENV_DIR = "RANGE_PROBE_DIR"
ENV_MAX_LINES = "RANGE_PROBE_MAX_LINES"
ENV_MAX_BYTES = "RANGE_PROBE_MAX_BYTES"
ENV_TTL_SECONDS = "RANGE_PROBE_TTL_SECONDS"

DEFAULT_MAX_LINES = 50_000
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_TTL_SECONDS = 24 * 60 * 60
MIN_TTL_SECONDS = 60
MAX_TTL_SECONDS = 30 * 24 * 60 * 60

_TRUE_VALUES = {"1", "true", "yes", "on"}

_SINKS_LOCK = threading.Lock()
_SINKS: dict[str, "_Sink"] = {}


def _truthy(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in _TRUE_VALUES


def _bounded_int(raw: Optional[str], default: int, lo: int, hi: int) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


def probe_enabled(environ: Optional[dict] = None) -> bool:
    source = os.environ if environ is None else environ
    return _truthy(source.get(ENV_ENABLED))


def probe_directory(cache_root: Optional[str] = None,
                    environ: Optional[dict] = None) -> Optional[str]:
    """Where event files live; None means persistence is not possible."""
    source = os.environ if environ is None else environ
    explicit = (source.get(ENV_DIR) or "").strip()
    if explicit:
        return explicit
    if cache_root:
        return os.path.join(cache_root, "_probe")
    return None


def material_id(video_id: str, variant: Optional[str], total_size: Optional[int]) -> str:
    """Anonymous 16-hex material key: one per confirmed file version and variant.

    Different variants and different total sizes never collide; a size the
    resolver never confirmed hashes the UNKNOWN_SIZE sentinel, which the
    report keeps in a separate, explicitly unconfirmed bucket.
    """
    seed = "\0".join((IDENTITY_SALT, str(video_id), str(variant or ""),
                      str(int(total_size) if total_size is not None else UNKNOWN_SIZE)))
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def job_ref(cache_id: Optional[str]) -> str:
    """Anonymous 12-hex task key; jobs without a cache id get a per-instance one."""
    seed = cache_id if cache_id else uuid.uuid4().hex
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


class _Sink:
    """One append-only event file per process and probe directory, size-capped."""

    def __init__(self, directory: str, environ: Optional[dict] = None):
        source = os.environ if environ is None else environ
        self.max_lines = _bounded_int(source.get(ENV_MAX_LINES), DEFAULT_MAX_LINES, 100, 2_000_000)
        self.max_bytes = _bounded_int(source.get(ENV_MAX_BYTES), DEFAULT_MAX_BYTES, 4096, 256 * 1024 * 1024)
        ttl = _bounded_int(source.get(ENV_TTL_SECONDS), DEFAULT_TTL_SECONDS, MIN_TTL_SECONDS, MAX_TTL_SECONDS)
        self._lock = threading.Lock()
        self._lines = 0
        self._bytes = 0
        self._pending = 0
        self._saturated = False
        self._broken = False
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self._prune_stale(directory, ttl)
        name = f"events-{os.getpid()}-{uuid.uuid4().hex[:8]}.jsonl"
        # "a" with O_APPEND keeps interleaved threads whole-line; the file is
        # only ever created here, so a second instance in this process shares it.
        self._handle = open(os.path.join(directory, name), "a", encoding="utf-8")
        atexit.register(self._close)

    def _close(self) -> None:
        try:
            with self._lock:
                self._handle.close()
        except Exception:
            pass

    @staticmethod
    def _prune_stale(directory: str, ttl_seconds: int) -> None:
        cutoff = time.time() - ttl_seconds
        for path in glob.glob(os.path.join(directory, "events-*.jsonl")):
            try:
                if os.stat(path).st_mtime < cutoff:
                    os.unlink(path)
            except OSError:
                continue

    def write(self, record: dict, flush: bool = True) -> bool:
        try:
            line = json.dumps(record, separators=(",", ":")) + "\n"
            payload = line.encode("utf-8")
            with self._lock:
                if self._broken:
                    return False
                if self._saturated:
                    return False
                if self._lines + 1 > self.max_lines or self._bytes + len(payload) > self.max_bytes:
                    self._saturated = True
                    marker = json.dumps({"v": EVENT_VERSION, "k": "sat", "ts": time.time()},
                                        separators=(",", ":")) + "\n"
                    try:
                        self._handle.write(marker)
                        self._handle.flush()
                    except OSError:
                        self._broken = True
                    return False
                self._handle.write(line)
                self._lines += 1
                self._bytes += len(payload)
                self._pending = 0 if flush else self._pending + 1
                if flush or self._pending >= 64:
                    # Unflushed records may survive at most 64 events; a killed
                    # process then loses a bounded tail, not the whole window.
                    self._handle.flush()
                    self._pending = 0
            return True
        except Exception:
            self._broken = True
            return False


def _get_sink(directory: str, environ: Optional[dict]) -> Optional[_Sink]:
    with _SINKS_LOCK:
        sink = _SINKS.get(directory)
        if sink is None:
            try:
                sink = _Sink(directory, environ)
            except Exception:
                return None
            _SINKS[directory] = sink
        return sink


class RangeProbe:
    """Per-gateway-instance event writer. None of its methods ever raises."""

    def __init__(self, sink: _Sink, video_id: str, variant: Optional[str],
                 cache_id: Optional[str]):
        self._sink = sink
        self._job = job_ref(cache_id)
        self._video = str(video_id)
        self._variant = variant
        self._mat = material_id(video_id, variant, None)
        self._size_confirmed = False
        self._ended = False
        self._lock = threading.Lock()

    def _emit(self, kind: str, *, flush: bool = True, **fields) -> None:
        try:
            record = {"v": EVENT_VERSION, "k": kind, "ts": time.time(),
                      "mat": self._mat, "job": self._job}
            record.update(fields)
            self._sink.write(record, flush=flush)
        except Exception:
            pass

    def note_size(self, total_size: Optional[int]) -> None:
        if total_size is None:
            return
        try:
            with self._lock:
                if self._size_confirmed:
                    return
                self._size_confirmed = True
                self._mat = material_id(self._video, self._variant, int(total_size))
            self._emit("meta", size=int(total_size), conf=1)
        except Exception:
            pass

    def note_network(self, start: int, end_exclusive: int, received: int, attempt: int) -> None:
        self._emit("net", s=int(start), e=int(end_exclusive), b=int(received),
                   a=int(attempt), conf=1 if self._size_confirmed else 0)

    def note_local_read(self, origin: str, start: int, end_exclusive: int,
                        served: int, block_bytes: int) -> None:
        self._emit("hit", src=origin, s=int(start), e=int(end_exclusive),
                   b=int(block_bytes), h=int(served), flush=False,
                   conf=1 if self._size_confirmed else 0)

    def note_reserve(self, start: int, byte_count: int) -> None:
        self._emit("resv", s=int(start), b=int(byte_count),
                   conf=1 if self._size_confirmed else 0)

    def note_refund(self, byte_count: int) -> None:
        self._emit("refund", b=int(byte_count),
                   conf=1 if self._size_confirmed else 0)

    def note_end(self, state: str) -> None:
        try:
            with self._lock:
                if self._ended:
                    return
                self._ended = True
        except Exception:
            pass
        self._emit("fin", st=str(state)[:40], conf=1 if self._size_confirmed else 0)


def new_probe(cache_root: Optional[str] = None, video_id: Optional[str] = None,
              variant: Optional[str] = None, cache_id: Optional[str] = None,
              environ: Optional[dict] = None) -> Optional[RangeProbe]:
    """Build a probe, or None when disabled or the sink cannot be created."""
    try:
        source = os.environ if environ is None else environ
        if not probe_enabled(source):
            return None
        directory = probe_directory(cache_root, source)
        if not directory or not video_id:
            return None
        sink = _get_sink(directory, source)
        if sink is None:
            return None
        return RangeProbe(sink, video_id, variant, cache_id)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Offline aggregation shared by tools/report_range_repeats.py and the tests.
# ---------------------------------------------------------------------------

# Numeric payload fields per event kind; anything else in these slots makes the
# line unusable and is counted as a bad line instead of reaching the math.
_EVENT_NUMBER_FIELDS = {
    "net": ("s", "e", "b", "a"),
    "hit": ("s", "e", "b", "h"),
    "resv": ("s", "b"),
    "refund": ("b",),
    "fin": (),
    "meta": ("size",),
}


def _coerce_int(value) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _normalize_event(record: dict) -> Optional[dict]:
    """Return a copy with typed fields, or None when the line cannot be trusted."""
    numbers = _EVENT_NUMBER_FIELDS.get(record.get("k"))
    if numbers is None:
        return None
    event = dict(record)
    raw_stamp = event.get("ts", 0.0)
    if isinstance(raw_stamp, bool) or not isinstance(raw_stamp, (int, float, str)):
        return None
    try:
        event["ts"] = float(raw_stamp)
    except ValueError:
        return None
    if not isinstance(event.get("mat"), str) or not isinstance(event.get("job", ""), str):
        return None
    for name in ("src", "st"):
        if name in event and not isinstance(event[name], str):
            return None
    for name in numbers:
        if name not in event:
            continue
        value = _coerce_int(event[name])
        if value is None:
            return None
        event[name] = value
    return event


def iter_event_files(paths: Iterable[str]) -> Iterator[str]:
    for path in paths:
        if os.path.isdir(path):
            yield from sorted(glob.glob(os.path.join(path, "events-*.jsonl")))
        elif os.path.isfile(path):
            yield path


def _parse_event_line(raw: str, stats: dict) -> Optional[dict]:
    """One JSONL line to a typed event; anything unusable is counted, never raised."""
    raw = raw.strip()
    if not raw:
        return None
    stats["lines"] += 1
    try:
        record = json.loads(raw)
    except ValueError:
        stats["bad_lines"] += 1
        return None
    if not isinstance(record, dict) or record.get("v") != EVENT_VERSION:
        stats["bad_lines"] += 1
        return None
    kind = record.get("k")
    if kind == "sat":
        stats["saturated_files"] += 1
        return None
    if kind not in _EVENT_NUMBER_FIELDS:
        return None  # a kind this version does not measure is skipped, not an error
    event = _normalize_event(record)
    if event is None:
        stats["bad_lines"] += 1
    return event


def _read_event_file(path: str, stats: dict, events: list[dict]) -> None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for raw in handle:
                event = _parse_event_line(raw, stats)
                if event is not None:
                    events.append(event)
    except OSError:
        stats["unreadable_files"] += 1


def read_events(paths: Iterable[str]) -> tuple[list[dict], dict]:
    """Parse event files; unreadable lines are counted, never fatal.

    A path given twice (for example a directory and one of its own files) is
    read once, so the reported bytes never double.
    """
    events: list[dict] = []
    stats = {"files": 0, "lines": 0, "bad_lines": 0, "saturated_files": 0,
             "unreadable_files": 0, "duplicate_paths": 0}
    seen: set[str] = set()
    for path in iter_event_files(paths):
        try:
            key = os.path.realpath(path)
        except OSError:
            key = path
        if key in seen:
            stats["duplicate_paths"] += 1
            continue
        seen.add(key)
        stats["files"] += 1
        _read_event_file(path, stats, events)
    return events, stats


def union_length(ranges: Iterable[tuple[int, int]]) -> int:
    """Total length of the union of half-open [start, end) intervals."""
    total = 0
    current_start = 0
    current_end = 0
    open_span = False
    for start, end in sorted((int(s), int(e)) for s, e in ranges if int(e) > int(s)):
        if open_span and start <= current_end:
            current_end = max(current_end, end)
            continue
        if open_span:
            total += current_end - current_start
        current_start, current_end, open_span = start, end, True
    if open_span:
        total += current_end - current_start
    return total


def _in_window(event: dict, since: Optional[float], until: Optional[float]) -> bool:
    try:
        stamp = float(event.get("ts", 0.0))
    except (TypeError, ValueError):
        return False
    if since is not None and stamp < since:
        return False
    if until is not None and stamp > until:
        return False
    return True


def _new_material() -> dict:
    return {
        "received_http_bytes": 0, "http_responses": 0, "http_attempts_failed": 0,
        "reserved_bytes": 0, "refunded_bytes": 0,
        "cache_hit_bytes": 0, "cache_hit_reads": 0, "local_disk_read_bytes": 0,
        "jobs": {}, "confirmed": False,
    }


def _count_unconfirmed(unconfirmed: dict, kind: str, event: dict) -> None:
    if kind == "net":
        unconfirmed["jobs"].add(str(event.get("job", "?")))
        unconfirmed["received"] += max(0, int(event.get("b", 0) or 0))
        unconfirmed["requests"] += 1
    elif kind == "resv":
        unconfirmed["reserved"] += max(0, int(event.get("b", 0) or 0))
    elif kind == "refund":
        unconfirmed["reserved"] -= max(0, int(event.get("b", 0) or 0))
    elif kind == "hit":
        unconfirmed["cache_hit"] += max(0, int(event.get("h", 0) or 0))


def _count_layer(entry: dict, job: dict, kind: str, event: dict) -> None:
    if kind == "net":
        received = max(0, int(event.get("b", 0) or 0))
        start = int(event.get("s", 0) or 0)
        entry["received_http_bytes"] += received
        entry["http_responses"] += 1
        if received <= 0:
            entry["http_attempts_failed"] += 1
        else:
            entry.setdefault("net_ranges", []).append((start, start + received))
            job["received"] += received
            job["ranges"].append((start, start + received))
    elif kind == "hit":
        entry["cache_hit_bytes"] += max(0, int(event.get("h", 0) or 0))
        entry["cache_hit_reads"] += 1
        if event.get("src") == "disk":
            entry["local_disk_read_bytes"] += max(0, int(event.get("b", 0) or 0))
    elif kind == "resv":
        entry["reserved_bytes"] += max(0, int(event.get("b", 0) or 0))
    elif kind == "refund":
        entry["refunded_bytes"] += max(0, int(event.get("b", 0) or 0))
    elif kind == "fin":
        job["finished"] = True


def _accumulate(materials: dict, unconfirmed: dict, event: dict) -> None:
    kind = event.get("k")
    entry = materials.setdefault(event.get("mat"), _new_material())
    job = entry["jobs"].setdefault(str(event.get("job", "?")), {
        "received": 0, "ranges": [], "finished": False,
    })
    conf = bool(event.get("conf")) or kind == "meta"
    if conf:
        entry["confirmed"] = True
    if kind == "meta":
        try:
            entry["total_size"] = int(event.get("size") or 0)
        except (TypeError, ValueError):
            pass
        return
    if not conf:
        _count_unconfirmed(unconfirmed, kind, event)
        return
    _count_layer(entry, job, kind, event)


def summarize(events: list[dict], since: Optional[float] = None,
              until: Optional[float] = None) -> dict:
    """Group measured events per material; the four cost layers stay separate.

    Repeated bytes are the sum of received response lengths minus the length
    of their union, split into within-task and across-task repeats so they add
    up exactly once (``in_task + across == total``). Cache hits and budget
    reservations are reported but never added to the HTTP numbers.
    """
    materials: dict[str, dict] = {}
    skipped_window = 0
    unconfirmed = {"jobs": set(), "received": 0, "requests": 0, "reserved": 0, "cache_hit": 0}
    for event in events:
        if not _in_window(event, since, until):
            skipped_window += 1
            continue
        if event.get("k") in ("net", "hit", "resv", "refund", "fin", "meta") \
                and isinstance(event.get("mat"), str):
            _accumulate(materials, unconfirmed, event)

    out_materials = {}
    totals = {"materials": 0, "jobs": 0, "received_http_bytes": 0, "http_responses": 0,
              "http_attempts_failed": 0,
              "unique_http_bytes": 0, "repeated_bytes_in_task": 0, "repeated_bytes_across_tasks": 0,
              "repeated_bytes_total": 0, "cache_hit_bytes": 0, "cache_hit_reads": 0,
              "local_disk_read_bytes": 0, "reserved_bytes": 0, "refunded_bytes": 0}
    for mat, entry in materials.items():
        if not entry["confirmed"]:
            continue  # unconfirmed material only counts in the coverage bucket
        all_ranges = entry.pop("net_ranges", [])
        per_job_union = 0
        in_task = 0
        for job in entry["jobs"].values():
            job_union = union_length(job["ranges"])
            per_job_union += job_union
            job["repeated_in_task"] = job["received"] - job_union
            in_task += job["repeated_in_task"]
            job.pop("ranges")
        union_all = union_length(all_ranges)
        repeated_total = entry["received_http_bytes"] - union_all
        entry.update({
            "unique_http_bytes": union_all,
            "repeated_bytes_in_task": in_task,
            "repeated_bytes_across_tasks": per_job_union - union_all,
            "repeated_bytes_total": repeated_total,
            "repeat_pct_of_received_http": (
                round(repeated_total * 100.0 / entry["received_http_bytes"], 2)
                if entry["received_http_bytes"] > 0 else 0.0),
            "jobs": dict(sorted(entry["jobs"].items())),
            "job_count": len(entry["jobs"]),
            "jobs_unfinished": sum(1 for data in entry["jobs"].values() if not data["finished"]),
        })
        out_materials[mat] = entry
        totals["materials"] += 1
        totals["jobs"] += entry["job_count"]
        for key in ("received_http_bytes", "http_responses", "http_attempts_failed",
                    "unique_http_bytes", "repeated_bytes_in_task",
                    "repeated_bytes_across_tasks",
                    "repeated_bytes_total", "cache_hit_bytes", "cache_hit_reads",
                    "local_disk_read_bytes", "reserved_bytes", "refunded_bytes"):
            totals[key] += entry[key]
    totals["repeat_pct_of_received_http"] = (
        round(totals["repeated_bytes_total"] * 100.0 / totals["received_http_bytes"], 2)
        if totals["received_http_bytes"] > 0 else 0.0)
    return {
        "version": EVENT_VERSION,
        "window": {"since": since, "until": until},
        "materials": out_materials,
        "totals": totals,
        "coverage": {
            "events_total": len(events),
            "events_outside_window": skipped_window,
            "unconfirmed_identity": {
                "jobs": sorted(unconfirmed["jobs"]),
                "received_http_bytes": unconfirmed["received"],
                "http_responses": unconfirmed["requests"],
                "reserved_bytes": unconfirmed["reserved"],
                "cache_hit_bytes": unconfirmed["cache_hit"],
            },
        },
        "disclaimer": ("Repeated bytes are potentially avoidable upstream traffic, "
                       "not a measured saving; provider (Telegram) bytes are not "
                       "attributable from the background gateway layer."),
    }
