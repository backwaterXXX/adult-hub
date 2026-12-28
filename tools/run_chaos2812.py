#!/usr/bin/env python3
"""Run the chaos-2812 scenarios against the tree on ``sys.path`` and dump JSON.

Usage:  python tools/run_chaos2812.py <out.json>

Isolate per tree: set PYTHONPATH to a checkout of either the v0.8.24 baseline
or the ef-ship candidate and point CONFIG_PATH at the telegram-only fixture. No
Telegram, no network, no database -- the manager talks to a local fake upstream.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tests"))

from chaos2812_lib import (
    BLOCK, Call, base_kw, make_manager, playout_model, run_stream, source,
    summarise,
)
from resolver.transfer_metrics import get_transfer_metrics


CEILING = 3.0     # wall-clock ceiling for one stream collection
CLOSE_CEILING = 1.5  # below s4b's 2.5 s un-killable window -> baseline close() flags hung


async def _safe_close(mgr) -> str:
    try:
        await asyncio.wait_for(mgr.close(), timeout=CLOSE_CEILING)
        return ""
    except asyncio.TimeoutError:
        return "close_hung"
    except Exception as e:
        return f"close_error:{type(e).__name__}"


def _rec(res, tag, expected, **kw):
    out, calls, arrivals, hung, err, delta = res
    first_ok = arrivals[0][0] if arrivals else None
    close = kw.pop("close", "")
    dropped = kw.pop("dropped_knobs", [])
    sc = summarise(tag, kw.pop("kind"), out, expected, calls, arrivals, hung, err,
                   delta, recovery_first_ok=first_ok, **kw)
    d = sc.as_dict()
    d["close"] = close
    d["dropped_knobs"] = dropped
    d["fault_calls"] = [(round(c.t, 3), c.offset, c.ok, c.raised) for c in calls][:24]
    return d


# --------------------------------------------------------------------------- #
async def s1_transient_loss(tag="loss_transient"):
    """Provider returns connection errors for ~0.5 s, then recovers."""
    total = 6 * BLOCK
    data = source(total)
    mgr = make_manager(**base_kw())
    t_start = time.monotonic()
    outage_end = 0.5

    async def fetch(off, ln):
        if (time.monotonic() - t_start) < outage_end:
            raise ConnectionResetError("0 bytes read on a total of 8 expected bytes")
        return data[off:off + ln]

    res = await run_stream(mgr, "tg:L1", 0, None, total, fetch, ceiling=CEILING)
    close = await _safe_close(mgr)
    d = _rec(res, tag, data, kind="loss", close=close,
             dropped_knobs=getattr(mgr, "_chaos_dropped_knobs", []))
    d["outage_window_s"] = outage_end
    return d


async def s2_permanent_loss(tag="loss_permanent"):
    """Provider is down forever: must terminate bounded, not hang, not loop."""
    total = 6 * BLOCK
    data = source(total)
    mgr = make_manager(**base_kw(block_resume_budget_seconds=1.5))

    async def fetch(off, ln):
        raise ConnectionResetError("network unreachable")

    res = await run_stream(mgr, "tg:L2", 0, None, total, fetch, ceiling=CEILING + 2.0)
    close = await _safe_close(mgr)
    d = _rec(res, tag, data[:0], kind="loss", close=close,
             dropped_knobs=getattr(mgr, "_chaos_dropped_knobs", []))
    d["note"] = "delivered must be a valid prefix (0 ok); no infinite refetch"
    return d


async def s3_midblock_break(tag="midblock_break"):
    """Break inside block index 2 after BLOCK//2 bytes were pulled upstream."""
    total = 4 * BLOCK
    data = source(total)
    mgr = make_manager(**base_kw())
    calls_seen = {"n": 0}

    async def fetch(off, ln):
        calls_seen["n"] += 1
        if calls_seen["n"] == 3:  # the request for block 2
            get_transfer_metrics().add_provider_payload(BLOCK // 2, "playback")
            raise ConnectionResetError("server closed the connection mid-block")
        return data[off:off + ln]

    res = await run_stream(mgr, "tg:M1", 0, None, total, fetch, ceiling=CEILING)
    close = await _safe_close(mgr)
    d = _rec(res, tag, data, kind="midblock", close=close,
             dropped_knobs=getattr(mgr, "_chaos_dropped_knobs", []))
    d["expect_resume_offset"] = 2 * BLOCK  # refetch must restart at the block edge
    d["resume_from_block_edge"] = any(
        c.offset == 2 * BLOCK for c in res[1] if c.t > 0 and c.ok)
    return d


async def s4_silence(tag="silence_recovers"):
    """One fetch hangs 2 s with no exception; stall-timeout must refetch."""
    total = 2 * BLOCK
    data = source(total)
    mgr = make_manager(**base_kw())
    n = {"c": 0}

    async def fetch(off, ln):
        n["c"] += 1
        if n["c"] == 1:
            await asyncio.sleep(2.0)
        return data[off:off + ln]

    res = await run_stream(mgr, "tg:S1", 0, None, total, fetch, ceiling=CEILING)
    close = await _safe_close(mgr)
    d = _rec(res, tag, data, kind="silence", close=close,
             dropped_knobs=getattr(mgr, "_chaos_dropped_knobs", []))
    d["stall_recovered_within"] = d["elapsed_s"]
    return d


async def s4b_silence_uncancelable(tag="reader_deadline_uncancelable"):
    """Attempt neither answers nor can be cancelled and the stall-timeout is
    disabled (download_timeout > ceiling): only a *reader* deadline (D1) ends the
    wait, and only detached attempts (D2) let close() finish. The baseline has
    neither knob -> reader hangs to the ceiling and close() is pinned."""
    total = 2 * BLOCK
    data = source(total)
    mgr = make_manager(**base_kw())
    n = {"c": 0}
    t0 = time.monotonic()

    async def fetch(off, ln):
        n["c"] += 1
        if n["c"] == 1:
            while time.monotonic() - t0 < 1.0:  # un-killable for 1.0 s only
                try:
                    await asyncio.sleep(0.1)
                except asyncio.CancelledError:
                    continue
            raise ConnectionResetError("worker finally released")
        return data[off:off + ln]

    res = await run_stream(mgr, "tg:S2", 0, None, total, fetch, ceiling=CEILING)
    close = await _safe_close(mgr)
    d = _rec(res, tag, data[:0], kind="silence", close=close,
             dropped_knobs=getattr(mgr, "_chaos_dropped_knobs", []))
    d["note"] = ("baseline has no demand_wait deadline (D1) and awaits the pinned "
                 "worker in close (D2); fully un-killable needs an external supervisor")
    return d


async def s7_abandon(tag="abandon_midstream"):
    """Reader takes one block then disconnects while the next block's first
    attempt is failing: any refetch for a block nobody wants is an orphan (D4)."""
    total = 6 * BLOCK
    data = source(total)
    get_transfer_metrics().reset()
    mgr = make_manager(**base_kw(workers=1, global_workers=1, read_ahead_bytes=0,
                                 timeout_retries=0, block_resume_budget_seconds=3.0))
    calls = []
    t0 = time.monotonic()
    block1_first = {"done": False}

    async def fetch(off, ln):
        ct = time.monotonic() - t0
        if off == BLOCK and not block1_first["done"]:
            block1_first["done"] = True
            calls.append((ct, off, "fail"))
            raise ConnectionResetError("mid-block drop")
        calls.append((ct, off, "ok"))
        get_transfer_metrics().add_provider_payload(ln, "playback")
        return data[off:off + ln]

    got = 0
    break_t = None
    err = ""
    try:
        gen = mgr.stream("tg:AB", 0, None, total, fetch)
        async for chunk in gen:
            got += len(chunk)
            if got >= BLOCK:
                break_t = time.monotonic() - t0
                break
        await gen.aclose()
    except Exception as e:
        err = type(e).__name__
    await asyncio.sleep(1.0)  # let a would-be orphan retry fire
    post = [c for c in calls if break_t is not None and c[0] > break_t + 0.02]
    close = await _safe_close(mgr)
    totals = get_transfer_metrics().snapshot()["totals"]
    return {
        "name": tag, "kind": "cancel",
        "delivered_bytes": got, "expected_bytes": BLOCK,
        "exact_prefix": got == BLOCK,
        "provider_calls": len(calls), "dup_refetch_offsets": 0,
        "orphan_calls_after_last_seek": len(post),
        "orphan_bytes_after_last_seek": len(post) * BLOCK,
        "elapsed_s": round(break_t or 0.0, 4), "recovery_s": None,
        "hung": False, "error": err,
        "metrics": {"provider_payload_bytes": totals.get("provider_payload_bytes", 0),
                    "client_bytes": totals.get("client_bytes", 0),
                    "provider_dropped_bytes": totals.get("provider_dropped_bytes", 0),
                    "cache_hit_bytes": totals.get("cache_hit_bytes", 0)},
        "smoothness": {}, "close": close,
        "dropped_knobs": getattr(mgr, "_chaos_dropped_knobs", []),
        "fault_calls": [(round(c[0], 3), c[1], c[2]) for c in calls][:24],
        "note": "no provider refetch may start after the reader left",
    }


async def s5_throttle(tag="throttle_slow"):
    """Live but slow upstream (rate < bitrate): transfer OK, picture starves."""
    total = 8 * BLOCK
    data = source(total)
    mgr = make_manager(**base_kw(download_timeout_seconds=3.0))
    per_byte_s = 0.000030  # ~33 KB/s effective, below the model bitrate

    async def fetch(off, ln):
        await asyncio.sleep(ln * per_byte_s)  # progress, just slow -> not silence
        return data[off:off + ln]

    res = await run_stream(mgr, "tg:T1", 0, None, total, fetch,
                           ceiling=CEILING + 6.0)
    close = await _safe_close(mgr)
    d = _rec(res, tag, data, kind="throttle", close=close,
             bitrate_bps=262144, buffer_bytes=2 * BLOCK,
             dropped_knobs=getattr(mgr, "_chaos_dropped_knobs", []))
    d["effective_kbps"] = round(total / max(d["elapsed_s"], 0.001) / 1024, 1)
    return d


async def s6_seek_burst(tag="seek_burst"):
    """Burst of 5 seeks on one session; only the final window may keep pulling."""
    total = 40 * BLOCK
    data = source(total)
    mgr = make_manager(**base_kw())
    sid = "sess-2812"
    # start positions of successive seeks (bytes)
    seeks = [0, 5 * BLOCK, 12 * BLOCK, 20 * BLOCK, 33 * BLOCK]
    all_calls: list[Call] = []
    arrivals: list[tuple[float, int]] = []
    combined = bytearray()
    hung = False
    err = ""
    delta_total: dict[str, int] = {}
    t0 = time.monotonic()
    last_seek = None

    for i, off in enumerate(seeks):
        n = {"c": 0}

        async def fetch(o, ln, _n=n, _i=i):
            _n["c"] += 1
            if _n["c"] == 1 and _i < len(seeks) - 1:
                # superseded windows: first block slow, giving the next seek time
                await asyncio.sleep(0.15)
            return data[o:o + ln]

        try:
            res = await run_stream(mgr, "tg:SB", off, BLOCK * 2, total, fetch,
                                   ceiling=CEILING, session_id=sid, start_wall=t0)
        except Exception as e:
            err = err or type(e).__name__
            continue
        out, calls, arr, hung_i, err_i, delta = res
        hung = hung or hung_i
        err = err or err_i
        all_calls.extend(calls)
        arrivals.extend(arr)
        combined.extend(out)
        last_seek = calls[-1].t if calls else last_seek
        for k, v in delta.items():
            delta_total[k] = delta_total.get(k, 0) + v

    close = await _safe_close(mgr)
    final_off, final_len = seeks[-1], BLOCK * 2
    expected = data[final_off:final_off + final_len]
    # build scenario manually to keep per-window expectations
    from chaos2812_lib import Scenario
    per_off: dict[int, int] = {}
    for c in all_calls:
        per_off[c.offset] = per_off.get(c.offset, 0) + 1
    orphan_calls = orphan_bytes = 0
    if last_seek is not None:
        lo = final_off // BLOCK * BLOCK
        hi = final_off + final_len
        for c in all_calls:
            if c.t > last_seek and not (lo <= c.offset < hi):
                orphan_calls += 1
                orphan_bytes += c.length
    sc = Scenario(name=tag, kind="seekburst", delivered=len(expected),
                  expected_bytes=len(expected),
                  exact_prefix=(combined[-len(expected):] == expected),
                  provider_calls=len(all_calls),
                  per_offset_calls=per_off,
                  dup_refetch_offsets=sum(1 for _, v in per_off.items() if v > 2),
                  orphan_calls_after_last_seek=orphan_calls,
                  orphan_bytes_after_last_seek=orphan_bytes,
                  elapsed_s=(arrivals[-1][0] if arrivals else 0.0),
                  hung=hung, error=err, metrics=delta_total)
    sc.smoothness = playout_model(arrivals, 262144, 2 * BLOCK).as_dict()
    d = sc.as_dict()
    d["close"] = close
    d["dropped_knobs"] = getattr(mgr, "_chaos_dropped_knobs", [])
    d["note"] = "only the last window may pull after the final seek"
    return d


ALL = [s1_transient_loss, s2_permanent_loss, s3_midblock_break, s4_silence,
       s4b_silence_uncancelable, s5_throttle, s6_seek_burst, s7_abandon]


async def amain(out_path: str) -> int:
    from resolver import telegram_stream as _ts
    meta = {
        "tree": os.path.abspath(os.path.join(os.path.dirname(_ts.__file__), "..")),
        "knobs": sorted(set(inspect_signature()) - {"self"}),
    }
    results = []
    for fn in ALL:
        get_transfer_metrics().reset()
        try:
            results.append(await fn())
        except Exception as e:
            results.append({"name": fn.__name__, "fatal": f"{type(e).__name__}: {e}"})
        await asyncio.sleep(0.05)  # let orphaned tasks settle between scenarios
    payload = {"meta": meta, "scenarios": results}
    with open(out_path, "w") as f:
        json.dump(payload, f, indent=2)
    print(f"wrote {out_path} ({len(results)} scenarios)")
    return 0


def inspect_signature():
    import inspect as _i
    from resolver.telegram_stream import ParallelTelegramStreamManager as M
    return set(_i.signature(M.__init__).parameters)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: run_chaos2812.py <out.json>", file=sys.stderr)
        sys.exit(2)
    raise SystemExit(asyncio.run(amain(sys.argv[1])))
