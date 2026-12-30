"""Opt-in, bounded measurement of repeated upstream range fetches (Etap 3A / T1).

The gateway in ``sync/video_fingerprints.py`` is the one layer that knows both
the byte range a background job asked the resolver for and the number of bytes
that actually arrived, so this recorder hooks there. Events go to one small
JSONL file per process under the range-cache (or ``RANGE_PROBE_DIR``); an
offline report compares half-open ``[start, end)`` intervals per material,
variant and window, and separates the four cost layers (budget reservations,
local cache reads, inter-service HTTP bytes, provider bytes) without ever
summing the same bytes across layers. Repeated bytes also split by request
attempt: what a retry (``a>1``) re-paid, and what overlapping first attempts
(``a=1``) fetched twice - only the second part is what de-duplication removes.
Each record stamps the writing process's ``pid`` and a short ``service`` role
tag, so concatenating or copying event files never loses that attribution.  The
tag names the process that fetched, not the package the gateway lives in: an
extraction child started as ``resolver.phash_subprocess_entry`` is a resolver
download even though it imports ``sync.video_fingerprints``.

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
import re
import sys
import threading
import time
import uuid
from typing import Callable, Iterable, Iterator, Optional

# v1 records are still readable (no ``pid``/``service``); v2 stamps them, so a
# report can attribute bytes to a container without trusting the file name,
# which ``cat events-*.jsonl > events.jsonl`` destroys (probe72 §5a).
EVENT_VERSION = 2
SUPPORTED_EVENT_VERSIONS = frozenset({1, EVENT_VERSION})
IDENTITY_SALT = "range-probe-v1"
UNKNOWN_SIZE = -1
UNLABELLED = "?"
MAX_SERVICE_CHARS = 32
_SERVICE_CHARS = re.compile(r"[^A-Za-z0-9._-]")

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
# Key is ``(directory, service_label)``, not the bare path (see ``_get_sink``).
_SINKS: dict[tuple[str, str], "_Sink"] = {}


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


def service_label(service: Optional[str]) -> str:
    """Short role tag for aggregation: never a path, host name or free text."""
    text = str(service or "").strip()[:MAX_SERVICE_CHARS]
    text = _SERVICE_CHARS.sub("", text)
    return text or UNLABELLED


def process_pid() -> int:
    try:
        return int(os.getpid())
    except (TypeError, ValueError):
        return 0


# The gateway is shared code: ``resolver/phash_subprocess_entry.py`` and
# ``resolver/video_visual_worker.py`` import it out of ``sync/``, so the module a
# probe lives in says nothing about the container that paid for the bytes.  A
# process therefore states its role where it starts, and one that never stated a
# role is read from the entry point the interpreter was executed as - never
# guessed, because a wrong tag silently books a resolver download to sync.
ENTRY_PACKAGE_ROLES = {"resolver": "resolver", "sync": "sync"}

_process_role_lock = threading.Lock()
_process_role: Optional[str] = None


def entry_point_role() -> str:
    """Role of the module this process was started as, or ``UNLABELLED``."""
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    package = str(getattr(spec, "name", "") or "").partition(".")[0]
    return ENTRY_PACKAGE_ROLES.get(package, UNLABELLED)


def declare_process_role(role: str) -> str:
    """Fix the producer role of this process; the first call wins.

    Startup code calls it once, before any fetch, so the tag cannot drift while a
    measurement window is open, and no operator marker is needed to set it.
    """
    global _process_role
    with _process_role_lock:
        if _process_role is None:
            _process_role = service_label(role)
        return _process_role


def process_role() -> str:
    """The role stamped on every event this process writes."""
    declared = _process_role
    return declared if declared is not None else entry_point_role()


class _Sink:
    """One append-only event file per process and probe directory, size-capped."""

    def __init__(self, directory: str, environ: Optional[dict] = None,
                 service: Optional[str] = None):
        source = os.environ if environ is None else environ
        self.max_lines = _bounded_int(source.get(ENV_MAX_LINES), DEFAULT_MAX_LINES, 100, 2_000_000)
        self.max_bytes = _bounded_int(source.get(ENV_MAX_BYTES), DEFAULT_MAX_BYTES, 4096, 256 * 1024 * 1024)
        ttl = _bounded_int(source.get(ENV_TTL_SECONDS), DEFAULT_TTL_SECONDS, MIN_TTL_SECONDS, MAX_TTL_SECONDS)
        # One role per process: the tag is fixed when the sink opens so every
        # line of this file carries the same aggregation key.
        self.pid = process_pid()
        self.service = service_label(service)
        self._lock = threading.Lock()
        self._lines = 0
        self._bytes = 0
        self._pending = 0
        self._saturated = False
        self._broken = False
        # The saturation marker is written outside the event budget, so its
        # size is reserved here: the cap then bounds the whole file, not just
        # the events. The timestamp is fixed-width, so the reservation is exact.
        self._marker_bytes = len(self._saturation_marker().encode("utf-8"))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self._prune_stale(directory, ttl)
        name = f"events-{self.pid}-{uuid.uuid4().hex[:8]}.jsonl"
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

    def _saturation_marker(self) -> str:
        return (f'{{"v":{EVENT_VERSION},"k":"sat","ts":{time.time():.3f},'
                f'"pid":{self.pid},"service":{json.dumps(self.service)}}}\n')

    def write(self, record: dict, flush: bool = True) -> bool:
        try:
            record.setdefault("pid", self.pid)
            record.setdefault("service", self.service)
            line = json.dumps(record, separators=(",", ":")) + "\n"
            payload = line.encode("utf-8")
            with self._lock:
                if self._broken:
                    return False
                if self._saturated:
                    return False
                if (self._lines + 1 > self.max_lines
                        or self._bytes + len(payload) + self._marker_bytes > self.max_bytes):
                    self._saturated = True
                    marker = self._saturation_marker()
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


def _get_sink(directory: str, environ: Optional[dict],
              service: Optional[str] = None) -> Optional[_Sink]:
    label = service_label(service)
    key = (directory, label)
    with _SINKS_LOCK:
        sink = _SINKS.get(key)
        if sink is None:
            try:
                sink = _Sink(directory, environ, label)
            except Exception:
                return None
            _SINKS[key] = sink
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
              environ: Optional[dict] = None,
              service: Optional[str] = None) -> Optional[RangeProbe]:
    """Build a probe, or None when disabled or the sink cannot be created.

    ``service`` is a short role tag (``sync``, ``resolver``) written into every
    event so an offline report can aggregate per container; it defaults to the
    role of the running process.  It is sanitised to ``[A-Za-z0-9._-]`` and
    carries no path, host name or user data.
    """
    try:
        source = os.environ if environ is None else environ
        if not probe_enabled(source):
            return None
        directory = probe_directory(cache_root, source)
        if not directory or not video_id:
            return None
        sink = _get_sink(directory, source, service or process_role())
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
    if not isinstance(record, dict):
        stats["bad_lines"] += 1
        return None
    version = record.get("v")
    if isinstance(version, bool) or version not in SUPPORTED_EVENT_VERSIONS:
        # v1 has no pid/service; it is still measured, only less precisely.
        stats["bad_lines"] += 1
        return None
    kind = record.get("k")
    if kind == "sat":
        stats["saturated_files"] += 1
        # The marker exists to say "this sink is incomplete"; keep its pid/service
        # so the gap is attributed to the container that hit it, not thrown away.
        label, pid = _process_key(record)
        bucket = stats.setdefault("saturated_by_process", {})
        marker = f"{label}|{pid}"
        bucket[marker] = bucket.get(marker, 0) + 1
        return None
    if kind not in _EVENT_NUMBER_FIELDS:
        return None  # a kind this version does not measure is skipped, not an error
    event = _normalize_event(record)
    if event is None:
        stats["bad_lines"] += 1
    return event


def new_stats() -> dict:
    """Fresh coverage counters for one ingestion pass; safe to JSON-dump."""
    return {"files": 0, "lines": 0, "bad_lines": 0, "saturated_files": 0,
            "unreadable_files": 0, "duplicate_paths": 0, "duplicate_files": 0,
            "overlapping_prefix_files": 0, "shared_window_files": 0,
            "multi_file_sinks": 0, "saturated_by_process": {}}


def _file_signature(path: str) -> Optional[tuple]:
    """Cheap identity for one event file, without holding its events in RAM.

    ``(dev, ino)`` collapses hard links and a symlink to the same file; a
    sampled content digest (whole file if small, else head/middle/tail)
    collapses a byte-for-byte copy or a rotation that was renamed but not
    truncated. Two distinct probe files disagree on size or on some sampled
    line, so a real second measurement is never mistaken for a copy - and if a
    file is unreadable here the caller still counts it, never trusts it.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    size = st.st_size
    try:
        with open(path, "rb") as handle:
            if size <= 3 * 4096:
                digest = hashlib.sha256(handle.read()).hexdigest()
            else:
                hasher = hashlib.sha256()
                handle.seek(0)
                hasher.update(handle.read(4096))
                handle.seek(size // 2)
                hasher.update(handle.read(4096))
                handle.seek(size - 4096)
                hasher.update(handle.read(4096))
                digest = hasher.hexdigest()
    except OSError:
        return None
    return (st.st_dev, st.st_ino, size, digest)


def _event_ts(event: dict) -> Optional[float]:
    """Timestamp one event states, or ``None`` when it states no usable one."""
    stamp = event.get("ts")
    if isinstance(stamp, bool):
        return None
    try:
        return float(stamp)
    except (TypeError, ValueError):
        return None


def _iter_event_file(path: str, stats: dict, on_span: Optional[Callable] = None) -> Iterator[dict]:
    """Stream one file's events; an unreadable file is counted, never fatal.

    ``on_span`` is called once per file with ``(sink, first_line, first_ts, last_ts)`` after the
    file is exhausted. That is all the caller needs to notice two files of one sink that begin at
    the same event or cover the same window - the partial overlap a whole-file content digest
    cannot see, because a rotation that kept writing and a truncated collection of one directory
    are both different bytes (revfinal §4). One hash per file, no event kept: the pass stays
    linear and the genuine repeats a retry produces are never touched.
    """
    sink: Optional[str] = None
    first_line: Optional[str] = None
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for raw in handle:
                event = _parse_event_line(raw, stats)
                if event is not None:
                    if sink is None:
                        label, pid = _process_key(event)
                        sink, first_line = f"{label}|{pid}", raw.strip()
                    moment = _event_ts(event)
                    if moment is not None:
                        # File order, not min/max: a mixed-scale log (a stamped header line) would
                        # otherwise collapse every window onto that one stamp.
                        if first_ts is None:
                            first_ts = moment
                        last_ts = moment
                    yield event
    except OSError:
        stats["unreadable_files"] += 1
    if on_span is not None and sink is not None:
        on_span(sink, first_line, first_ts, last_ts)


def _note_file_span(stats: dict, sink_files: dict[str, int], sink_prefixes: set,
                    sink_windows: set, sink: str, first_line: str,
                    first_ts: Optional[float], last_ts: Optional[float]) -> None:
    """One file's span into the three overlap counters; no event is kept, no file is revisited.

    A sink that starts where another file of the same sink starts, or that states the same
    ``(first, last)`` window, overlaps it by more than a legal repeat, so the caller has to say
    so instead of printing a number (revfinal §4).
    """
    sink_files[sink] = sink_files.get(sink, 0) + 1
    if sink_files[sink] == 2:
        stats["multi_file_sinks"] += 1
    prefix = (sink, hashlib.sha256(first_line.encode("utf-8", "replace")).hexdigest())
    if prefix in sink_prefixes:
        stats["overlapping_prefix_files"] += 1
    sink_prefixes.add(prefix)
    if first_ts is not None:
        window = (sink, first_ts, last_ts)
        if window in sink_windows:
            stats["shared_window_files"] += 1
        sink_windows.add(window)


def iter_events(paths: Iterable[str],
                stats: Optional[dict] = None) -> Iterator[dict]:
    """Parse event files lazily, one event at a time, into a shared stats dict.

    Nothing here keeps a list of events: the caller (``summarize``) folds each
    event into per-material aggregates and lets it go, so peak memory tracks
    the responses that must be unioned, not the total line count (verify836
    §3: the old list pinned ~1.1 KiB/line, ~2.1-2.5 GiB at 2 million lines).
    ``stats`` fills as the generator is consumed and is complete only once
    exhausted.

    Three independent guards stop the denominator double-counting, and every
    skip is reported rather than silent: a path given twice (a directory and
    one of its own files, or the same file listed again) is read once
    (``duplicate_paths``); a hard link or symlink to an already-read file
    (``duplicate_files``) and a byte-identical copy/rotation (``duplicate_files``)
    are skipped via ``_file_signature``. Genuine repeats - a retry at a later
    timestamp, or the same block fetched by a second task - are DIFFERENT
    events and are deliberately kept, because they are the signal, not a
    copy artifact.

    A *partial* overlap is the case no whole-file digest can catch: file B
    continuing where file A stopped, or one directory collected twice under
    different bytes. Nothing is merged or dropped there (event-level de-dup
    across files would need unbounded memory, and merging would erase legal
    repeats), so it is only measured and named: ``overlapping_prefix_files``
    counts files starting at an event a file of the same ``service|pid``
    already started at, and ``shared_window_files`` counts files restating one
    sink's whole (first, last) window. A report reading either number above
    zero must not present its totals as a measurement (revfinal §4).
    """
    if stats is None:
        stats = new_stats()
    seen_paths: set[str] = set()
    seen_inodes: set[tuple] = set()
    seen_sigs: set[tuple] = set()
    # Two small per-file fingerprints, never a pairwise scan: a sink that starts where another
    # file of the same sink starts, or that states the same window, overlaps it by more than a
    # legal repeat, and the caller has to say so instead of printing a number (revfinal §4).
    sink_prefixes: set[tuple[str, str]] = set()
    sink_windows: set[tuple] = set()
    sink_files: dict[str, int] = {}

    def note_span(sink: str, first_line: str, first_ts: Optional[float],
                  last_ts: Optional[float]) -> None:
        _note_file_span(stats, sink_files, sink_prefixes, sink_windows,
                        sink, first_line, first_ts, last_ts)

    for path in iter_event_files(paths):
        try:
            real = os.path.realpath(path)
        except OSError:
            real = path
        if real in seen_paths:
            stats["duplicate_paths"] += 1
            continue
        seen_paths.add(real)
        signature = _file_signature(path)
        if signature is None:
            stats["files"] += 1  # present but unreadable: counted, then reported
            stats["unreadable_files"] += 1
            continue
        dev_ino = (signature[0], signature[1])
        content = signature[2:]
        if dev_ino in seen_inodes or content in seen_sigs:
            stats["duplicate_files"] += 1
            continue
        seen_inodes.add(dev_ino)
        seen_sigs.add(content)
        stats["files"] += 1
        yield from _iter_event_file(path, stats, note_span)


def read_events(paths: Iterable[str]) -> tuple[list[dict], dict]:
    """Eager variant of ``iter_events``: a list of every event plus stats.

    Kept for callers and tests that want random access to a small window; the
    report and any 2-million-line run should use ``iter_events`` directly so
    the events are never all resident at once.
    """
    stats = new_stats()
    return list(iter_events(paths, stats)), stats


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


def _claim_span(claimed: list[list[int]], start: int, end: int) -> int:
    """Bytes of ``[start, end)`` already claimed, then mark the span claimed.

    ``claimed`` stays sorted and disjoint, so summing what this returns over a
    material reproduces ``received - union`` exactly: every repeated byte is
    charged once, to the response that re-fetched it.
    """
    lo, hi = 0, len(claimed)
    while lo < hi:
        mid = (lo + hi) // 2
        if claimed[mid][1] <= start:
            lo = mid + 1
        else:
            hi = mid
    first = lo
    while hi < len(claimed) and claimed[hi][0] < end:
        hi += 1
    overlap = 0
    for index in range(first, hi):
        span_start, span_end = claimed[index]
        overlap += min(end, span_end) - max(start, span_start)
    if hi > first:
        start = min(start, claimed[first][0])
        end = max(end, claimed[hi - 1][1])
        claimed[first:hi] = [[start, end]]
    else:
        claimed.insert(first, [start, end])
    return max(0, overlap)


def _process_key(event: dict) -> tuple[str, int]:
    """Aggregation key for one sink; v1 records have no pid/service yet."""
    pid = event.get("pid")
    try:
        pid = -1 if pid is None or isinstance(pid, bool) else int(pid)
    except (TypeError, ValueError):
        pid = -1
    service = event.get("service")
    label = service if isinstance(service, str) and service else UNLABELLED
    return (label, pid)


def _new_process(label: str, pid: int) -> dict:
    """Additive-only per-process row; unions live at the material level."""
    return {"service": label, "pid": pid, "events": 0, "http_responses": 0,
            "received_http_bytes": 0, "responses_with_attempt_gt1": 0,
            "repeated_bytes_total": 0, "repeated_bytes_retry_attempts": 0,
            "repeated_bytes_overlapping_fetches": 0,
            "cache_hit_bytes": 0, "cache_hit_reads": 0,
            "reserved_bytes": 0, "refunded_bytes": 0,
            "labelled": pid >= 0 and label != UNLABELLED}


# Every per-process column is additive over events, so summing process rows
# reproduces the material totals; no union or unique figure is stored here.
_PROCESS_FIELDS = ("events", "http_responses", "received_http_bytes",
                   "responses_with_attempt_gt1", "repeated_bytes_total",
                   "repeated_bytes_retry_attempts",
                   "repeated_bytes_overlapping_fetches",
                   "cache_hit_bytes", "cache_hit_reads",
                   "reserved_bytes", "refunded_bytes")


def _attribute_attempts(spans: list[tuple], process_rows: dict) -> int:
    """Bytes a retry (``a>1``) re-paid; every other repeat is an ``a=1`` overlap.

    Spans are claimed in arrival order, so the total charged here equals
    ``received - union`` while each byte is attributed to exactly one response,
    and through it to one sink.
    """
    claimed: list[list[int]] = []
    retry_repeats = 0
    for _stamp, start, end, attempt, pkey in sorted(spans):
        overlap = _claim_span(claimed, start, end)
        if not overlap:
            continue
        row = process_rows.get(pkey)
        if row is not None:
            row["repeated_bytes_total"] += overlap
            if attempt > 1:
                row["repeated_bytes_retry_attempts"] += overlap
            else:
                row["repeated_bytes_overlapping_fetches"] += overlap
        if attempt > 1:
            retry_repeats += overlap
    return retry_repeats


def _merge_processes(processes: dict, process_rows: dict) -> None:
    for pkey, row in process_rows.items():
        merged = processes.setdefault(pkey, _new_process(pkey[0], pkey[1]))
        for field in _PROCESS_FIELDS:
            merged[field] += row[field]


def _ratio(bytes_part: int, denominator: int, places: int = 2) -> float:
    return round(bytes_part * 100.0 / denominator, places) if denominator > 0 else 0.0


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
        "jobs": {}, "confirmed": False, "net_spans": [], "process_rows": {},
        "responses_with_attempt_gt1": 0, "repeated_bytes_retry_attempts": 0,
        "repeated_bytes_overlapping_fetches": 0,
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


def _attempt_of(event: dict) -> int:
    """Request attempt number of a response; a missing tag is a first attempt."""
    attempt = _coerce_int(event.get("a"))
    return attempt if attempt is not None and attempt > 0 else 1


def _count_layer(entry: dict, job: dict, kind: str, event: dict) -> None:
    if kind == "net":
        received = max(0, int(event.get("b", 0) or 0))
        start = int(event.get("s", 0) or 0)
        attempt = _attempt_of(event)
        entry["received_http_bytes"] += received
        entry["http_responses"] += 1
        if attempt > 1:
            entry["responses_with_attempt_gt1"] += 1
        if received <= 0:
            entry["http_attempts_failed"] += 1
        else:
            entry.setdefault("net_ranges", []).append((start, start + received))
            try:
                stamp = float(event.get("ts", 0.0) or 0.0)
            except (TypeError, ValueError):
                stamp = 0.0
            entry["net_spans"].append((stamp, start, start + received, attempt,
                                       _process_key(event)))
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


def _count_process(entry: dict, kind: str, event: dict) -> None:
    """Add one event to its sink's row, kept under the material it belongs to.

    Per-process rows stay nested under the material so an unconfirmed material
    can never leak its bytes into the process table that mirrors the totals.
    """
    key = _process_key(event)
    row = entry["process_rows"].get(key)
    if row is None:
        row = entry["process_rows"][key] = _new_process(key[0], key[1])
    row["events"] += 1
    if kind == "net":
        row["http_responses"] += 1
        row["received_http_bytes"] += max(0, int(event.get("b", 0) or 0))
        if _attempt_of(event) > 1:
            row["responses_with_attempt_gt1"] += 1
    elif kind == "hit":
        row["cache_hit_bytes"] += max(0, int(event.get("h", 0) or 0))
        row["cache_hit_reads"] += 1
    elif kind == "resv":
        row["reserved_bytes"] += max(0, int(event.get("b", 0) or 0))
    elif kind == "refund":
        row["refunded_bytes"] += max(0, int(event.get("b", 0) or 0))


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
    _count_process(entry, kind, event)


def summarize(events: Iterable[dict], since: Optional[float] = None,
              until: Optional[float] = None) -> dict:
    """Group measured events per material; the four cost layers stay separate.

    ``events`` may be a list or a lazy generator (``iter_events``): it is folded
    in a single pass and never re-walked or materialised here, so a
    2-million-line window costs its per-material response spans, not a second
    full copy of every event.

    Repeated bytes are the sum of received response lengths minus the length
    of their union, split into within-task and across-task repeats so they add
    up exactly once (``in_task + across == total``). Cache hits and budget
    reservations are reported but never added to the HTTP numbers.
    """
    materials: dict[str, dict] = {}
    skipped_window = 0
    events_total = 0
    unconfirmed = {"jobs": set(), "received": 0, "requests": 0, "reserved": 0, "cache_hit": 0}
    for event in events:
        events_total += 1
        if not _in_window(event, since, until):
            skipped_window += 1
            continue
        if event.get("k") in ("net", "hit", "resv", "refund", "fin", "meta") \
                and isinstance(event.get("mat"), str):
            _accumulate(materials, unconfirmed, event)

    processes: dict[tuple[str, int], dict] = {}
    out_materials = {}
    totals = {"materials": 0, "jobs": 0, "received_http_bytes": 0, "http_responses": 0,
              "http_attempts_failed": 0, "responses_with_attempt_gt1": 0,
              "unique_http_bytes": 0, "repeated_bytes_in_task": 0, "repeated_bytes_across_tasks": 0,
              "repeated_bytes_total": 0, "repeated_bytes_retry_attempts": 0,
              "repeated_bytes_overlapping_fetches": 0,
              "cache_hit_bytes": 0, "cache_hit_reads": 0,
              "local_disk_read_bytes": 0, "reserved_bytes": 0, "refunded_bytes": 0}
    for mat, entry in materials.items():
        if not entry["confirmed"]:
            continue  # unconfirmed material only counts in the coverage bucket
        all_ranges = entry.pop("net_ranges", [])
        spans = entry.pop("net_spans", [])
        process_rows = entry.pop("process_rows", {})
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
        retry_repeats = _attribute_attempts(spans, process_rows)
        _merge_processes(processes, process_rows)
        received = entry["received_http_bytes"]
        entry.update({
            "unique_http_bytes": union_all,
            "repeated_bytes_in_task": in_task,
            "repeated_bytes_across_tasks": per_job_union - union_all,
            "repeated_bytes_total": repeated_total,
            "repeated_bytes_retry_attempts": retry_repeats,
            "repeated_bytes_overlapping_fetches": repeated_total - retry_repeats,
            "repeat_pct_of_received_http": _ratio(repeated_total, received),
            "retry_repeat_pct_of_received_http": _ratio(retry_repeats, received, 4),
            "avoidable_pct_of_received_http": _ratio(repeated_total - retry_repeats, received, 4),
            "attempt_gt1_response_pct": _ratio(entry["responses_with_attempt_gt1"],
                                               entry["http_responses"], 4),
            "jobs": dict(sorted(entry["jobs"].items())),
            "job_count": len(entry["jobs"]),
            "jobs_unfinished": sum(1 for data in entry["jobs"].values() if not data["finished"]),
        })
        out_materials[mat] = entry
        totals["materials"] += 1
        totals["jobs"] += entry["job_count"]
        for key in ("received_http_bytes", "http_responses", "http_attempts_failed",
                    "responses_with_attempt_gt1",
                    "unique_http_bytes", "repeated_bytes_in_task",
                    "repeated_bytes_across_tasks",
                    "repeated_bytes_total", "repeated_bytes_retry_attempts",
                    "repeated_bytes_overlapping_fetches",
                    "cache_hit_bytes", "cache_hit_reads",
                    "local_disk_read_bytes", "reserved_bytes", "refunded_bytes"):
            totals[key] += entry[key]
    received_all = totals["received_http_bytes"]
    repeated_all = totals["repeated_bytes_total"]
    totals["repeat_pct_of_received_http"] = _ratio(repeated_all, received_all)
    totals["in_task_pct_of_received_http"] = _ratio(
        totals["repeated_bytes_in_task"], received_all)
    totals["retry_repeat_pct_of_received_http"] = _ratio(
        totals["repeated_bytes_retry_attempts"], received_all, 4)
    totals["avoidable_pct_of_received_http"] = _ratio(
        totals["repeated_bytes_overlapping_fetches"], received_all, 4)
    totals["retry_pct_of_repeated_bytes"] = _ratio(
        totals["repeated_bytes_retry_attempts"], repeated_all, 4)
    totals["avoidable_pct_of_repeated_bytes"] = _ratio(
        totals["repeated_bytes_overlapping_fetches"], repeated_all, 4)
    totals["attempt_gt1_response_pct"] = _ratio(
        totals["responses_with_attempt_gt1"], totals["http_responses"], 4)
    measured = totals["received_http_bytes"] > 0
    savings = {
        "avoidable_http_bytes": totals["repeated_bytes_overlapping_fetches"],
        "pct_of_denominator": totals["avoidable_pct_of_received_http"],
        "retry_floor_bytes": totals["repeated_bytes_retry_attempts"],
        "retry_floor_pct_of_denominator": totals["retry_repeat_pct_of_received_http"],
        "retry_pct_of_repeated_bytes": totals["retry_pct_of_repeated_bytes"],
        # The ROADMAP "Teraz 3" target row ("within-block duplicate share of the
        # HTTP layer, ~6.0% -> ~0.1%") is a BYTES measure. Report it in bytes,
        # never under a count: this is the target's own unit and denominator.
        "target_row_bytes_pct": totals["in_task_pct_of_received_http"],
        "target_row_bytes_unit": "% of HTTP bytes received (within-block repeats)",
        # The 53/47,651 figure is a COUNT of responses (a>1 responses over all
        # responses). It is an order-of-magnitude proxy for "~0.1%", NOT the byte
        # target, and it does not confirm a byte number (verify836 §1).
        "target_row_response_count_pct": totals["attempt_gt1_response_pct"],
        "target_row_response_count_unit": "% of HTTP responses (a count, not bytes)",
        "target_row_pct": totals["attempt_gt1_response_pct"],
        "denominator_bytes": totals["received_http_bytes"],
        "denominator": "HTTP bytes received by the background gateway in this window",
        "measured": measured,
        "status": "measured" if measured else "no data",
        "not_a_saving_yet": (
            "Repeated bytes are potentially avoidable traffic, not a measured saving; "
            "provider (Telegram) bytes are not attributable from this layer."),
    }
    unlabelled = [row for row in processes.values() if not row["labelled"]]
    return {
        "version": EVENT_VERSION,
        "window": {"since": since, "until": until},
        "materials": out_materials,
        "totals": totals,
        "savings": savings,
        "processes": [dict(row, pid=row["pid"] if row["pid"] >= 0 else None)
                      for row in sorted(processes.values(),
                                        key=lambda row: (-row["received_http_bytes"],
                                                         row["service"], row["pid"]))],
        "coverage": {
            "events_total": events_total,
            "events_outside_window": skipped_window,
            "process_attribution": {
                "processes": len(processes),
                "labelled_processes": len(processes) - len(unlabelled),
                "unlabelled_events": sum(row["events"] for row in unlabelled),
                "status": "measured" if processes and not unlabelled else (
                    "no data" if not processes else "partial"),
                "note": ("v1 event files carry no pid/service, so their bytes cannot "
                         "be tied to a container; nothing is estimated in their place."),
            },
            "unconfirmed_identity": {
                "jobs": sorted(unconfirmed["jobs"]),
                "received_http_bytes": unconfirmed["received"],
                "http_responses": unconfirmed["requests"],
                "reserved_bytes": unconfirmed["reserved"],
                "cache_hit_bytes": unconfirmed["cache_hit"],
            },
        },
        "invariants": {
            "in_task_plus_across_equals_total": (
                totals["repeated_bytes_in_task"] + totals["repeated_bytes_across_tasks"]
                == totals["repeated_bytes_total"]),
            "retry_plus_overlap_equals_total": (
                totals["repeated_bytes_retry_attempts"]
                + totals["repeated_bytes_overlapping_fetches"]
                == totals["repeated_bytes_total"]),
            "process_rows_add_up_to_total": (
                sum(row["repeated_bytes_total"] for row in processes.values())
                == totals["repeated_bytes_total"]),
        },
        "disclaimer": ("Repeated bytes are potentially avoidable upstream traffic, "
                       "not a measured saving; provider (Telegram) bytes are not "
                       "attributable from the background gateway layer."),
    }
