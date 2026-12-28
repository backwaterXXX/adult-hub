#!/usr/bin/env python3
"""chaos-network-2812 runner: the 4 new chaos classes, measured ON vs OFF.

Usage:  python tools/run_chaos_network2812.py <out.json> [--arm on|off|both] [--repeat N]

Isolates the adaptive playback reserve *in-process only*: the arm sets
``PLAYBACK_BUFFER_HYSTERESIS_ENABLED`` in this test process' environment before
constructing a manager. No repo config, no compose file, no production flag is
touched, and nothing is tuned on these numbers -- the runner reports both arms.

Per scenario it records transfer facts (byte-exactness, digest, upstream trips,
resume time, orphans), an offline playout model (underrun/gap), memory (peak RSS
of the process plus the manager's own cached+in-flight watermark) and the reserve
diagnostics the tree exposes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests"))

import chaos2812_lib as lib
import test_chaos_network2812 as net
from resolver.transfer_metrics import get_transfer_metrics

BLOCK = lib.BLOCK
CEILING = 10.0
ARM_FLAG = "PLAYBACK_BUFFER_HYSTERESIS_ENABLED"


def vm_hwm_kib() -> int:
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return net.rss_kib()


async def _close(mgr):
    """Bounded close: a hung teardown is itself a finding worth recording."""
    try:
        await asyncio.wait_for(mgr.close(), timeout=1.5)
        return ""
    except asyncio.TimeoutError:
        return "close_hung"
    except Exception as e:
        return f"close_error:{type(e).__name__}"


async def _drain(gen, *, t0, out, arrivals, calls=None, role="viewer", on_sample=None):
    """Collect one generator, tagging every yielded chunk and provider trip."""
    async def _f():
        async for chunk in gen:
            now = time.monotonic() - t0
            arrivals.append((now, len(chunk), role))
            out.extend(chunk)
            if on_sample is not None:
                on_sample()
    hung = False
    err = ""
    try:
        await asyncio.wait_for(_f(), timeout=CEILING)
    except asyncio.TimeoutError:
        hung = True
        err = "stream_timeout_ceiling"
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    return out, arrivals, hung, err


def _record(tag, kind, *, expected, out, calls, arrivals, hung, err, mgr,
            last_seek=None, final_window=None, bitrate=128 * 1024, extra=None):
    """One scenario row: transfer facts, smoothness, memory, reserve diagnostics."""
    exp = expected[:len(expected)] if expected is not None else b""
    exact = bytes(out) == exp
    prefix = exp.startswith(bytes(out))
    ml = [c for c in calls if str(c.raised).startswith("ml:")]
    viewer = [c for c in calls if c not in ml]
    # per-offset trips are counted *within* the viewer key only: ML readers reuse the
    # same offsets on their own keys, so a global offset histogram is meaningless here.
    per_off = {}
    for c in viewer:
        per_off[c.offset] = per_off.get(c.offset, 0) + 1
    ok_viewer = [c.t for c in viewer if c.ok]
    bad_viewer = [c.t for c in viewer if not c.ok]
    recovery = None
    for b in bad_viewer:
        nxt = [t for t in ok_viewer if t >= b]
        if nxt:
            recovery = max(recovery or 0.0, round(nxt[0] - b, 4))
    v_arr = [(t, n) for t, n, r in arrivals if r == "viewer"]
    smooth = lib.playout_model(v_arr, bitrate_bps=bitrate, buffer_bytes=4 * BLOCK)
    orphans = 0
    if last_seek is not None and final_window is not None:
        lo, hi = final_window
        orphans = sum(1 for c in calls if c.t > last_seek and not (lo <= c.offset < hi))
    row = {
        "name": tag,
        "kind": kind,
        "exact_bytes": exact,
        "byte_prefix_ok": prefix,
        "delivered_bytes": len(out),
        "expected_bytes": len(exp),
        "digest_matches": (hashlib.sha256(bytes(out)).hexdigest()
                           == hashlib.sha256(exp).hexdigest()),
        "viewer_calls": len(viewer),
        "provider_calls": len(calls),
        "max_trips_per_offset": max(per_off.values(), default=0),
        "recovery_s": recovery,
        "first_viewer_byte_s": round(v_arr[0][0], 4) if v_arr else None,
        "hung": hung,
        "error": err,
        "orphans_after_last_seek": orphans,
        "smoothness": smooth.as_dict(),
        "peak_resident_bytes": int(net.resident_peak(mgr)),
        "advice": _advice(mgr),
    }
    if extra:
        row.update(extra)
    return row


def _advice(mgr):
    try:
        d = mgr.get_adaptive_advice()
    except Exception as e:
        return {"advice_error": type(e).__name__}
    keep = ("reserve_held", "reserve_transitions", "reserve_scope", "read_ahead_blocks",
            "parallel_downloads", "buffer_seconds", "desired_buffer_seconds", "reason")
    return {k: d.get(k) for k in keep if k in d}


# --------------------------------------------------------------------------- #
async def c1_flapping(arm, flaps=3, duty=0.15, period=0.45):
    """REPEATED disconnects: the link goes down ``flaps`` times on one session."""
    total = 8 * BLOCK
    data = lib.source(total)
    mgr = lib.make_manager(**lib.base_kw(block_resume_budget_seconds=6.0, error_retries=3))
    t0 = time.monotonic()
    doomed = net.flap_call_ids(flaps)
    calls = []
    n = {"c": 0}

    async def fetch(off, ln):
        n["c"] += 1
        now = time.monotonic()
        net.observe_residency(mgr)
        if n["c"] in doomed:
            calls.append(lib.Call(off, ln, now - t0, False, "ConnectionResetError"))
            raise ConnectionResetError("link dropped")
        calls.append(lib.Call(off, ln, now - t0, True))
        return data[off:off + ln]

    out, arrivals, hung, err = await _drain(
        mgr.stream("tg:FLP", 0, None, total, fetch, playback_session_id=f"flp-{arm}"),
        t0=t0, out=bytearray(), arrivals=[], calls=None)
    cl = await _close(mgr)
    return _record(f"flapping_x{flaps}", "repeated_disconnect", expected=data, out=out,
                   calls=calls, arrivals=arrivals, hung=hung, err=err, mgr=mgr,
                   extra={"outage_windows": flaps, "outage_duty_s": duty, "close": cl})


async def c2_variable_bw(arm, *, slow_rate, slow_from_blk, slow_to_blk, label,
                         read_ahead=0):
    """VARIABLE throughput: fast, then below bitrate, then fast again."""
    total = 8 * BLOCK
    data = lib.source(total)
    mgr = lib.make_manager(**lib.base_kw(download_timeout_seconds=2.0, error_retries=2,
                                         read_ahead_bytes=read_ahead))
    t0 = time.monotonic()
    calls = []

    async def fetch(off, ln):
        now = time.monotonic() - t0
        blk = off // BLOCK
        rate = slow_rate if slow_from_blk <= blk < slow_to_blk else 4 * 1024 * 1024
        net.observe_residency(mgr)
        await asyncio.sleep(ln / rate)
        calls.append(lib.Call(off, ln, now, True))
        return data[off:off + ln]

    out, arrivals, hung, err = await _drain(
        mgr.stream("tg:VBW", 0, None, total, fetch, playback_session_id=f"vbw-{arm}"),
        t0=t0, out=bytearray(), arrivals=[], calls=None)
    cl = await _close(mgr)
    return _record(f"variable_bw_{label}", "variable_throughput", expected=data, out=out,
                   calls=calls, arrivals=arrivals, hung=hung, err=err, mgr=mgr,
                   extra={"slow_rate_bps": slow_rate, "slow_blocks": [slow_from_blk, slow_to_blk],
                          "close": cl})


async def c3_seek_flap(arm):
    """SEEKING during loss: each new window meets an outage on its first trip."""
    total = 32 * BLOCK
    data = lib.source(total)
    mgr = lib.make_manager(**lib.base_kw())
    t0 = time.monotonic()
    seeks = [0, 6 * BLOCK, 14 * BLOCK, 22 * BLOCK]
    length = 2 * BLOCK
    all_calls = []
    out = bytearray()
    arrivals = []
    hung_any = False
    err_any = ""
    exact = True
    last_seek_t = 0.0
    for i, off in enumerate(seeks):
        fl = t0 + 0.05 + i * 0.4
        w = [(fl, fl + 0.12)]
        n = {"c": 0}

        async def fetch(o, ln, _w=w, _n=n):
            _n["c"] += 1
            now = time.monotonic()
            net.observe_residency(mgr)
            if _n["c"] == 1 and _w:
                all_calls.append(lib.Call(o, ln, now - t0, False, "ConnectionResetError"))
                raise ConnectionResetError("drop right after seek")
            all_calls.append(lib.Call(o, ln, now - t0, True))
            return data[o:o + ln]

        last_seek_t = time.monotonic() - t0
        o, a, hung, err = await _drain(
            mgr.stream("tg:SK", off, length, total, fetch, playback_session_id=f"sk-{arm}"),
            t0=t0, out=bytearray(), arrivals=[], calls=None)
        arrivals.extend(a)
        hung_any = hung_any or hung
        err_any = err_any or err
        exact = exact and (bytes(o) == data[off:off + length])
        out = o  # last window is the one that must survive
    cl = await _close(mgr)
    return _record("seek_flap", "seek_during_loss", expected=data[seeks[-1]:seeks[-1] + length],
                   out=out, calls=all_calls, arrivals=arrivals, hung=hung_any, err=err_any,
                   mgr=mgr, last_seek=last_seek_t,
                   final_window=(seeks[-1], seeks[-1] + length),
                   extra={"seek_offsets": seeks, "all_windows_exact": exact, "close": cl})


async def c4_concurrent_ml(arm, *, ml_jobs=2, flapping=True):
    """CONCURRENT ML: viewer plus background=True reads sharing one pool."""
    total = 6 * BLOCK
    data = lib.source(total)
    ml_total = 6 * BLOCK
    ml_data = lib.source(ml_total)
    mgr = lib.make_manager(**lib.base_kw(workers=2, global_workers=2,
                                         read_ahead_bytes=2 * BLOCK))
    t0 = time.monotonic()
    doomed = net.flap_call_ids(3) if flapping else set()
    calls = []
    arrivals = []
    vout = bytearray()
    ml_out = {}
    n = {"c": 0}

    async def vfetch(off, ln):
        n["c"] += 1
        now = time.monotonic()
        net.observe_residency(mgr)
        if n["c"] in doomed:
            calls.append(lib.Call(off, ln, now - t0, False, "ConnectionResetError"))
            raise ConnectionResetError("link dropped")
        calls.append(lib.Call(off, ln, now - t0, True))
        await asyncio.sleep(0.01)
        return data[off:off + ln]

    async def mfetch(off, ln, tag):
        now = time.monotonic()
        net.observe_residency(mgr)
        calls.append(lib.Call(off, ln, now - t0, True, f"ml:{tag}"))
        await asyncio.sleep(0.02)
        return ml_data[off:off + ln]

    async def ml(idx):
        o = bytearray()
        tag = f"ml{idx}"
        await _drain(mgr.stream(f"tg:ML{idx}", 0, None, ml_total,
                                lambda a, b, _t=tag: mfetch(a, b, _t), background=True),
                     t0=t0, out=o, arrivals=arrivals, calls=None, role=tag)
        ml_out[tag] = len(o)

    # role tagging for the viewer arrivals: collect into the shared list explicitly
    async def viewer2():
        gen = mgr.stream("tg:VIEW", 0, None, total, vfetch, playback_session_id=f"ml-{arm}")
        hung = False
        err = ""
        try:
            async def _f():
                async for chunk in gen:
                    arrivals.append((time.monotonic() - t0, len(chunk), "viewer"))
                    vout.extend(chunk)
                    net.observe_residency(mgr)
            await asyncio.wait_for(_f(), timeout=CEILING)
        except asyncio.TimeoutError:
            hung = True
            err = "stream_timeout_ceiling"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        results["viewer_hung"] = hung
        results["viewer_err"] = err

    results = {}
    await asyncio.gather(viewer2(), *[ml(i) for i in range(ml_jobs)])
    cl = await _close(mgr)
    row = _record("concurrent_ml", "ml_contention", expected=data, out=vout, calls=calls,
                  arrivals=arrivals, hung=results.get("viewer_hung", False),
                  err=results.get("viewer_err", ""), mgr=mgr,
                  extra={"ml_jobs": ml_jobs, "ml_bytes": ml_out,
                         "ml_exact": dict(ml_out),
                         "provider_calls_total": len(calls), "close": cl})
    row["ml_bytes_expected"] = ml_total
    return row


async def c5_reserve_variable(arm, *, profile="down_then_up"):
    """The adaptive-reserve ON/OFF pair: bandwidth *moves* so the desired plan
    oscillates, which is the only situation where hysteresis can differ from
    replaying every sample. Deep prefetch + a real bitrate so the plan is not
    the 'default' early-return."""
    total = 16 * BLOCK
    data = lib.source(total)
    mgr = lib.make_manager(**lib.base_kw(workers=2, global_workers=2,
                                         read_ahead_bytes=8 * BLOCK,
                                         max_cache_bytes=64 * BLOCK,
                                         download_timeout_seconds=2.5,
                                         error_retries=2,
                                         block_resume_budget_seconds=8.0))
    t0 = time.monotonic()
    calls = []
    slow = {4, 5, 6, 7, 8, 9} if profile == "down_then_up" else {1, 2, 8, 9, 10, 11}

    async def fetch(off, ln):
        now = time.monotonic() - t0
        blk = off // BLOCK
        rate = 8 * 1024 if blk in slow else 4 * 1024 * 1024
        net.observe_residency(mgr)
        calls.append(lib.Call(off, ln, now, True))
        await asyncio.sleep(ln / rate)
        get_transfer_metrics().add_provider_payload(ln, "playback")
        return data[off:off + ln]

    out = bytearray()
    arrivals = []
    hung = False
    err = ""
    try:
        async def _f():
            async for chunk in mgr.stream("tg:RSV", 0, None, total, fetch,
                                          bitrate_bps=1_000_000,
                                          playback_session_id=f"rsv-{arm}"):
                arrivals.append((time.monotonic() - t0, len(chunk), "viewer"))
                out.extend(chunk)
                net.observe_residency(mgr)
        await asyncio.wait_for(_f(), timeout=14.0)
    except asyncio.TimeoutError:
        hung = True
        err = "stream_timeout_ceiling"
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
    mid = _advice(mgr)
    cl = await _close(mgr)
    row = _record(f"reserve_{profile}", "adaptive_reserve_on_off", expected=data, out=out,
                  calls=calls, arrivals=arrivals, hung=hung, err=err, mgr=mgr,
                  bitrate=1_000_000,
                  extra={"slow_blocks": sorted(slow), "close": cl,
                         "advice_mid_transfer": mid, "reserve_enabled_in_process":
                         os.environ.get(ARM_FLAG)})
    return row


SCENARIOS = [
    ("reserve_down_then_up", lambda arm: c5_reserve_variable(arm, profile="down_then_up")),
    ("reserve_late_dip", lambda arm: c5_reserve_variable(arm, profile="late_dip")),
    ("flapping_x3", lambda arm: c1_flapping(arm, flaps=3)),
    ("flapping_x6", lambda arm: c1_flapping(arm, flaps=6, period=0.3, duty=0.1)),
    ("variable_bw_half", lambda arm: c2_variable_bw(arm, slow_rate=8 * 1024,
                                                    slow_from_blk=2, slow_to_blk=6,
                                                    label="half")),
    ("variable_bw_quarter", lambda arm: c2_variable_bw(arm, slow_rate=12 * 1024,
                                                       slow_from_blk=2, slow_to_blk=6,
                                                       label="quarter")),
    ("variable_bw_reserve", lambda arm: c2_variable_bw(arm, slow_rate=12 * 1024,
                                                       slow_from_blk=1, slow_to_blk=7,
                                                       label="reserve", read_ahead=4 * BLOCK)),
    ("seek_flap", c3_seek_flap),
    ("concurrent_ml", c4_concurrent_ml),
    ("concurrent_ml_3", lambda arm: c4_concurrent_ml(arm, ml_jobs=3)),
]


async def run_arm(arm, repeat):
    os.environ[ARM_FLAG] = "1" if arm == "on" else "0"
    rows = []
    for name, fn in SCENARIOS:
        for i in range(repeat):
            get_transfer_metrics().reset()
            before = vm_hwm_kib()
            t = time.monotonic()
            try:
                row = await fn(arm)
            except Exception as e:
                row = {"name": name, "kind": "crash", "error": f"{type(e).__name__}: {e}"}
            row["variant"] = f"{arm}#{i}"
            row["arm"] = arm
            row["repeat"] = i
            row["wall_s"] = round(time.monotonic() - t, 3)
            row["process_peak_rss_kib_after"] = vm_hwm_kib()
            row["process_rss_delta_kib"] = max(0, vm_hwm_kib() - before)
            rows.append(row)
    return rows


def main():
    out_path = sys.argv[1]
    arm = "both"
    repeat = 1
    if "--arm" in sys.argv:
        arm = sys.argv[sys.argv.index("--arm") + 1]
    if "--repeat" in sys.argv:
        repeat = int(sys.argv[sys.argv.index("--repeat") + 1])
    arms = ["off", "on"] if arm == "both" else [arm]
    payload = {"flag": ARM_FLAG, "arms": arms, "repeat": repeat, "rows": []}
    for a in arms:
        payload["rows"].extend(asyncio.run(run_arm(a, repeat)))
    with open(out_path, "w") as fh:
        json.dump(payload, fh, indent=1, sort_keys=True)
    bad = [r for r in payload["rows"]
           if not r.get("exact_bytes", False) or r.get("hung") or r.get("kind") == "crash"]
    print(f"scenarios={len(payload['rows'])} defective={len(bad)}")
    for r in payload["rows"]:
        print(f"  {r['arm']:>3} #{r.get('repeat')} {r['name']:<18} exact={r.get('exact_bytes')} "
              f"rec={r.get('recovery_s')} underrun={r.get('smoothness', {}).get('underrun_s')} "
              f"calls={r.get('provider_calls')} orph={r.get('orphans_after_last_seek')} "
              f"resident={r.get('peak_resident_bytes')} err={r.get('error','')[:40]}")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
