"""Isolated chaos harness for Telegram-playback resilience (chaos-2812).

Runs the *real* ``ParallelTelegramStreamManager`` against a *local fake
upstream* only -- no Telegram, no host network changes, no database, no files.
Same scenarios are meant to run on the v0.8.24 baseline and on the ef-ship
candidate (retry + cache + live), so results are directly comparable.

The five chaos classes from the task:

    loss      internet loss: upstream answers with connection errors for a
              window (transient) or forever (permanent).
    midblock  a connection drops *inside* a block, after some bytes were pulled.
    silence   the fetch neither raises nor returns (the connection stops talking),
              including the harder variant where the provider ignores
              cancellation so the attempt can never be reaped.
    throttle  the upstream is live but slower than playback -> transfer still
              succeeds, but the picture can starve (transfer != smoothness).
    seekburst a burst of seeks on one session; superseded windows must stop
              pulling (no orphaned downloads), only the last window continues.

Transfer facts (did the right bytes arrive, how many upstream trips, was it
bounded) and *picture smoothness* (an offline playout model on the arrival
schedule: underrun seconds / biggest gap) are reported separately on purpose.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


# --------------------------------------------------------------------------- #
# fake upstream
# --------------------------------------------------------------------------- #
def source(total: int) -> bytes:
    """Deterministic, content-distinct bytes so gaps/duplicates are detectable."""
    return bytes((i * 7 + 3) % 256 for i in range(total))


BLOCK = 8192


class FloodWait(Exception):
    def __init__(self, seconds: float) -> None:
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


# --------------------------------------------------------------------------- #
# metrics snapshot helpers
# --------------------------------------------------------------------------- #
def _snapshot_totals(metrics) -> Dict[str, int]:
    return dict(metrics.snapshot().get("totals", {}))


# --------------------------------------------------------------------------- #
# playout / smoothness model (offline arithmetic on the arrival schedule)
# --------------------------------------------------------------------------- #
@dataclass
class Smoothness:
    underrun_s: float
    biggest_gap_s: float
    first_byte_s: float
    delivered_bytes: int
    playout_span_s: float
    max_interarrival_gap_s: float = 0.0

    def as_dict(self) -> Dict[str, float]:
        return {
            "underrun_s": round(self.underrun_s, 4),
            "biggest_gap_s": round(self.biggest_gap_s, 4),
            "first_byte_s": round(self.first_byte_s, 4),
            "playout_span_s": round(self.playout_span_s, 4),
            "max_interarrival_gap_s": round(self.max_interarrival_gap_s, 4),
            "delivered_bytes": self.delivered_bytes,
        }


def playout_model(arrivals: List[Tuple[float, int]], bitrate_bps: int,
                  buffer_bytes: int) -> Smoothness:
    """Simulate a player draining at ``bitrate_bps`` over the arrival schedule.

    ``arrivals`` is a list of (relative_seconds, n_bytes) as chunks were yielded
    by the generator. The player starts consuming one buffer-full of lookahead
    after the first byte arrives; whenever the buffer is drained ahead of an
    arrival the timeline stalls -> that wall-clock gap is counted as underrun.
    This is the actual-picture metric, decoupled from transfer correctness.
    """
    if not arrivals:
        return Smoothness(0.0, 0.0, 0.0, 0, 0.0)
    rate = max(bitrate_bps / 8.0, 1.0)  # bytes/s
    delivered = sum(n for _, n in arrivals)
    buffer = 0.0
    clock = arrivals[0][0]
    first = clock
    underrun = 0.0
    biggest = 0.0
    starved_at: Optional[float] = None
    for t, n in arrivals:
        # drain between last clock and this arrival
        need = (t - clock) * rate
        if need <= buffer:
            buffer -= need
        else:
            gap = (need - buffer) / rate
            underrun += gap
            if starved_at is None:
                starved_at = clock + buffer / rate
            biggest = max(biggest, gap)
            buffer = 0.0
        clock = t
        buffer = min(buffer + n, buffer_bytes)
        if starved_at is not None and buffer > 0:
            starved_at = None
    end = clock
    max_gap = 0.0
    for prev, cur in zip(arrivals, arrivals[1:]):
        max_gap = max(max_gap, cur[0] - prev[0])
    return Smoothness(underrun, biggest, first, delivered, end - first, max_gap)


# --------------------------------------------------------------------------- #
# scenario bookkeeping
# --------------------------------------------------------------------------- #
@dataclass
class Call:
    offset: int
    length: int
    t: float           # relative seconds when the request was made
    ok: bool           # did bytes come back
    raised: str = ""   # exception class name if it raised


@dataclass
class Scenario:
    name: str
    kind: str
    # transfer
    delivered: int = 0
    digest: str = ""
    exact_prefix: bool = False
    expected_bytes: int = 0
    provider_calls: int = 0
    per_offset_calls: Dict[int, int] = field(default_factory=dict)
    dup_refetch_offsets: int = 0
    orphan_calls_after_last_seek: int = 0
    orphan_bytes_after_last_seek: int = 0
    elapsed_s: float = 0.0
    recovery_s: Optional[float] = None
    hung: bool = False
    error: str = ""
    # metrics snapshot deltas
    metrics: Dict[str, int] = field(default_factory=dict)
    # smoothness
    smoothness: Dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, object]:
        return {
            "name": self.name,
            "kind": self.kind,
            "delivered_bytes": self.delivered,
            "expected_bytes": self.expected_bytes,
            "exact_prefix": self.exact_prefix,
            "digest": self.digest,
            "provider_calls": self.provider_calls,
            "dup_refetch_offsets": self.dup_refetch_offsets,
            "orphan_calls_after_last_seek": self.orphan_calls_after_last_seek,
            "orphan_bytes_after_last_seek": self.orphan_bytes_after_last_seek,
            "elapsed_s": round(self.elapsed_s, 4),
            "recovery_s": None if self.recovery_s is None else round(self.recovery_s, 4),
            "hung": self.hung,
            "error": self.error,
            "metrics": self.metrics,
            "smoothness": self.smoothness,
        }


def make_manager(**pref):
    """Instantiate the tree's manager, passing only knobs that tree accepts.

    The v0.8.24 baseline has no ``error_retries`` / ``block_resume_budget_seconds``
    / ``demand_wait_deadline_seconds``; the candidate does. Introspecting lets the
    identical scenario run on both.
    """
    from resolver.telegram_stream import ParallelTelegramStreamManager as M
    allowed = set(inspect.signature(M.__init__).parameters) - {"self"}
    kw = {k: v for k, v in pref.items() if k in allowed}
    dropped = {k: v for k, v in pref.items() if k not in allowed}
    m = M(**kw)
    m._chaos_dropped_knobs = sorted(dropped)
    return m


def base_kw(**over) -> dict:
    kw = {
        "workers": 2, "global_workers": 2, "block_size": BLOCK, "read_ahead_bytes": 0,
        "max_cache_bytes": 32 * BLOCK, "cache_ttl_seconds": 300,
        "download_timeout_seconds": 0.4, "timeout_retries": 1,
        "error_retries": 2, "block_resume_budget_seconds": 5.0,
        "demand_wait_deadline_seconds": 1.2,
    }
    kw.update(over)
    return kw


# --------------------------------------------------------------------------- #
# core runner: collect a stream while recording an arrival schedule + calls
# --------------------------------------------------------------------------- #
async def run_stream(mgr, key, offset, length, total, fetch, *, ceiling,
                     session_id=None, start_wall=None, last_seek_wall=None):
    from resolver.transfer_metrics import get_transfer_metrics
    metrics = get_transfer_metrics()
    before = _snapshot_totals(metrics)
    calls: List[Call] = []
    arrivals: List[Tuple[float, int]] = []
    t0 = start_wall if start_wall is not None else time.monotonic()
    out = bytearray()

    # wrap the raw fetch so we observe every upstream trip with timing
    def metered(off, ln):
        async def _f(o: int, ln: int) -> bytes:
            ct = time.monotonic() - t0
            try:
                res = await fetch(o, ln)
                calls.append(Call(o, ln, ct, True))
                metrics.add_provider_payload(len(res), "playback")
                return res
            except asyncio.CancelledError:
                calls.append(Call(o, ln, ct, False, "CancelledError"))
                raise
            except Exception as e:  # record any upstream fault
                calls.append(Call(o, ln, ct, False, type(e).__name__))
                raise
        return _f(off, ln)

    first_ok_after_t0: Optional[float] = None
    async def consume():
        nonlocal first_ok_after_t0
        gen = mgr.stream(key, offset, length, total, metered,
                         playback_session_id=session_id)
        async for chunk in gen:
            ct = time.monotonic() - t0
            out.extend(chunk)
            arrivals.append((ct, len(chunk)))
            if first_ok_after_t0 is None:
                first_ok_after_t0 = ct

    hung = False
    err = ""
    try:
        await asyncio.wait_for(consume(), timeout=ceiling)
    except asyncio.TimeoutError:
        hung = True
        err = "stream_timeout_ceiling"
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    await asyncio.sleep(0)  # let detached/orphan tasks append late calls
    after = _snapshot_totals(metrics)
    delta = {k: after.get(k, 0) - before.get(k, 0) for k in after}
    return out, calls, arrivals, hung, err, delta


def summarise(name: str, kind: str, out: bytearray, expected: bytes,
              calls: List[Call], arrivals: List[Tuple[float, int]], hung: bool,
              err: str, delta: Dict[str, int], *, expected_bytes: Optional[int] = None,
              last_seek: Optional[float] = None, final_window: Optional[Tuple[int, int]] = None,
              bitrate_bps: int = 65536, buffer_bytes: int = 4 * BLOCK,
              recovery_first_ok: Optional[float] = None) -> Scenario:
    exp = expected if expected_bytes is None else expected[:expected_bytes]
    exact = bytes(out) == exp[:len(out)] and len(out) >= (expected_bytes or len(exp))
    per_off: Dict[int, int] = {}
    for c in calls:
        per_off[c.offset] = per_off.get(c.offset, 0) + 1
    # a "dup refetch" = same block offset requested more than twice (nested retry),
    # one repeat is a legitimate bounded resume.
    dup = sum(1 for _, n in per_off.items() if n > 2)
    orphan_calls = orphan_bytes = 0
    if last_seek is not None and final_window is not None:
        lo, hi = final_window
        for c in calls:
            if c.t > last_seek and not (lo <= c.offset < hi):
                orphan_calls += 1
                orphan_bytes += c.length
    sc = Scenario(name=name, kind=kind, delivered=len(out),
                  digest=hashlib.sha256(bytes(out)).hexdigest()[:12],
                  exact_prefix=exact,
                  expected_bytes=len(exp), provider_calls=len(calls),
                  per_offset_calls=per_off, dup_refetch_offsets=dup,
                  orphan_calls_after_last_seek=orphan_calls,
                  orphan_bytes_after_last_seek=orphan_bytes,
                  hung=hung, error=err, metrics=delta)
    sc.recovery_s = recovery_first_ok
    if arrivals:
        sc.elapsed_s = arrivals[-1][0]
    sc.smoothness = playout_model(arrivals, bitrate_bps, buffer_bytes).as_dict()
    return sc
