#!/usr/bin/env python3
"""Offline measurement of the pHash range server: bytes, time and pHash per profile.

Synthetic MP4s are served through the production ``_RangeHandler`` /
``_FaststartMP4`` pair, a local file stands in for the Telegram range gateway,
and FFmpeg runs with exactly the arguments ``sync/video_fingerprints.py`` uses.
Nothing here touches the network, the resolver or Telegram.

    probe_phash_range_transfer.py phash    --media-dir /tmp/phash-probe [--legacy]
    probe_phash_range_transfer.py film     --media-dir /tmp/phash-probe [--legacy]
    probe_phash_range_transfer.py windows  --media-dir /tmp/phash-probe
    probe_phash_range_transfer.py split    --media-dir /tmp/phash-probe

``phash`` runs one complete ``telegram_phash`` attempt per profile and reports the
digest, the bytes the transfer budget charged and the wall time; ``film`` replays
Stash's 25 sample positions against one server and reports them per film; both
accept ``--legacy`` to serve open-ended requests to EOF, as 0.6.54+ did, and
``--rate-mib`` to pace the local upstream like the fingerprint rate limiter.
``windows`` and ``split`` measure one frame at a time to answer what FFmpeg
actually needs: the smallest response cap it still completes under, and that cap
for the header probe and for a seek separately.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from io import BytesIO
from typing import Optional

# Run as a script: make the checkout importable so `sync.*` resolves.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

MIB = 1024 * 1024
PROBE_BLOCK = 1024 * 1024
PROFILES: dict[str, dict] = {
    # name: duration (s), size, video bitrate, container hint
    "short-low": {"duration": 120, "size": "640x360", "bitrate": "500k"},
    "short-high": {"duration": 300, "size": "1280x720", "bitrate": "4000k"},
    "long-low": {"duration": 1441, "size": "640x360", "bitrate": "700k"},
    "long-high": {"duration": 1441, "size": "1280x720", "bitrate": "3000k"},
    "short-fat": {"duration": 300, "size": "1920x1080", "bitrate": "12000k"},
    # A 2 s GOP is what a production encoder usually leaves behind, and it is the
    # distance FFmpeg decodes forward from the keyframe it seeks to.
    "long-prod": {"duration": 1441, "size": "1280x720", "bitrate": "3000k", "gop": 50},
}


def media_path(media_dir: str, name: str) -> str:
    return os.path.join(media_dir, f"{name}.mp4")


def build_media(media_dir: str, name: str, *, faststart: bool = False) -> str:
    """Encode one synthetic film once; later runs reuse it."""
    profile = PROFILES[name]
    path = media_path(media_dir, name + ("-faststart" if faststart else ""))
    if os.path.exists(path):
        return path
    os.makedirs(media_dir, exist_ok=True)
    command = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i",
        f"testsrc2=size={profile['size']}:rate=25:duration={profile['duration']}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={profile['duration']}",
        "-c:v", "libx264", "-preset", "ultrafast", "-b:v", profile["bitrate"],
        "-g", str(profile.get("gop", 250)), "-keyint_min", str(profile.get("gop", 250)),
        "-sc_threshold", "0",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-shortest",
    ]
    if faststart:
        command += ["-movflags", "+faststart"]
    subprocess.run(command + [path], check=True, timeout=1800)
    return path


class LocalRangeGateway:
    """The ``FingerprintBudget`` surface, backed by a local file.

    Reads are aligned to ``PROBE_BLOCK`` and charged in full, exactly like the
    production gateway charges Telegram blocks, so ``bytes_read`` here means the
    same thing as ``FingerprintBudget.bytes_read`` on a real job.
    """

    def __init__(self, path: str, block: int = PROBE_BLOCK):
        self.path = path
        self.fd = os.open(path, os.O_RDONLY)
        self.size = os.fstat(self.fd).st_size
        self.total_size = self.size
        self.block = block
        self.budget = 1 << 62
        self.bytes_read = 0
        self.upstream_requests = 0
        self.blocks: list[tuple[int, int]] = []
        self.segments: list[tuple[int, bytes]] = []

    def close(self) -> None:
        os.close(self.fd)

    def load_size(self) -> int:
        return self.size

    def _read_block(self, start: int, length: int) -> bytes:
        self.upstream_requests += 1
        self.blocks.append((start, length))
        self.bytes_read += length
        return os.pread(self.fd, length, start)

    def _memory_step(self, cursor: int, data: bytearray, target: int) -> int:
        for start, block in self.segments:
            if start <= cursor < start + len(block):
                take = min(target - len(data), start + len(block) - cursor)
                data.extend(block[cursor - start:cursor - start + take])
                return take
        return 0

    def fetch(self, start: int, requested_end: int):
        if start < 0 or start >= self.size or requested_end < start:
            raise ValueError("Invalid Telegram byte range")
        requested_end = min(requested_end, self.size - 1)
        target = requested_end - start + 1
        data = bytearray()
        cursor = start
        while len(data) < target:
            served = self._memory_step(cursor, data, target)
            if served:
                cursor += served
                continue
            fetch_start = cursor // self.block * self.block
            length = min(self.block, self.size - fetch_start)
            self.segments.append((fetch_start, self._read_block(fetch_start, length)))
        return start + len(data) - 1, bytes(data)


def _window_patch(window):
    """Make ``range_window_limit`` answer ``window`` for one measurement.

    A callable is answered call by call, so the first response of a run (the
    header probe) can be capped differently from the seek responses.
    """
    from sync import fingerprint_mp4

    original = fingerprint_mp4.range_window_limit
    if callable(window):
        fingerprint_mp4.range_window_limit = window
    else:
        fingerprint_mp4.range_window_limit = lambda: window
    return original


def _legacy_patch():
    """Emulate the pre-fix server: answer open-ended requests to EOF, default socket."""
    import socketserver

    from sync import fingerprint_mp4

    original_window = fingerprint_mp4._RangeHandler.response_window
    original_setup = fingerprint_mp4._RangeHandler.setup
    fingerprint_mp4._RangeHandler.response_window = lambda _self, _start, _total: None
    fingerprint_mp4._RangeHandler.setup = socketserver.StreamRequestHandler.setup
    return original_window, original_setup


def _legacy_restore(saved) -> None:
    from sync import fingerprint_mp4

    fingerprint_mp4._RangeHandler.response_window, fingerprint_mp4._RangeHandler.setup = saved


def _restore_window(original) -> None:
    from sync import fingerprint_mp4

    fingerprint_mp4.range_window_limit = original


def ffmpeg_frame(ffmpeg: str, url: str, timestamp: float, timeout: float = 120.0):
    """Exactly the argv ``_extract_sample_frame`` builds for one pHash frame."""
    started = time.monotonic()
    try:
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss",
             str(timestamp), "-seekable", "1", "-i", url, "-frames:v", "1", "-vf",
             "scale=160:-2", "-f", "image2pipe", "-vcodec", "bmp", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
        )
        return result, time.monotonic() - started, None
    except subprocess.TimeoutExpired:
        return None, time.monotonic() - started, "timeout"


def sample_times(duration: float) -> list[float]:
    from sync.video_fingerprints import _stash_sample_times

    return _stash_sample_times(duration)


def frame_image(raw: bytes):
    from PIL import Image

    return Image.open(BytesIO(raw)).convert("RGBA")


def film_phash(frames: list) -> str:
    from stash_phash.video import combine_images

    from sync.video_fingerprints import _stash_phash

    return _stash_phash(combine_images(frames))


class _Result:
    """The bits of ``subprocess.CompletedProcess`` the probe reports."""

    def __init__(self, returncode: int, stdout: bytes, stderr: bytes):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def production_frame(session, ffmpeg: str, timestamp: float):
    """One frame through ``_extract_sample_frame``: the ladder a real job walks."""
    from PIL import Image

    from sync import video_fingerprints as vf

    started = time.monotonic()
    try:
        image = vf._extract_sample_frame(ffmpeg, session.url, timestamp,
                                         time.monotonic() + 120.0, session.gateway,
                                         session.server, Image)
    except Exception as exc:  # the probe reports, it does not repair
        return (_Result(1, b"", str(exc).encode()[:400]), time.monotonic() - started,
                None, None)
    return (_Result(0, b"frame", b""), time.monotonic() - started, None, image)


class Session:
    """One production-shaped range server over a local file."""

    def __init__(self, path: str):
        from sync.video_fingerprints import _start_range_server

        self.gateway = LocalRangeGateway(path)
        self.server, self.thread = _start_range_server(self.gateway)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/video.mp4"
        self.setup_bytes = self.gateway.bytes_read

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.gateway.close()


def run_film(path: str, duration: float, window, ffmpeg: str,
             positions: Optional[list[float]] = None, *, single_attempt: bool = False) -> dict:
    """Replay the sample positions a pHash job walks, against one server.

    By default each position goes through ``_extract_sample_frame``, the path a
    real job uses, retry ladder included; ``single_attempt`` calls FFmpeg once so
    one window can be measured in isolation.
    """
    from sync import video_fingerprints as vf

    original = _window_patch(window)
    real_run = vf.subprocess.run
    launches = []

    def counting_run(argv, **kwargs):
        launches.append(argv)
        return real_run(argv, **kwargs)

    session = Session(path)
    frames = []
    per_frame = []
    try:
        vf.subprocess.run = counting_run if not single_attempt else real_run
        times = sample_times(duration) if positions is None else positions
        for timestamp in times:
            before = session.gateway.bytes_read
            blocks_before = len(session.gateway.blocks)
            requests_before = len(session.server.request_ranges)
            if single_attempt:
                result, elapsed, timed_out = ffmpeg_frame(ffmpeg, session.url, timestamp)
            else:
                result, elapsed, timed_out, image = production_frame(
                    session, ffmpeg, timestamp)
            entry = {
                "timestamp": round(timestamp, 3),
                "seconds": round(elapsed, 3),
                "bytes": session.gateway.bytes_read - before,
                "requests": len(session.server.request_ranges) - requests_before,
                "ranges": session.server.request_ranges[requests_before:],
                "blocks": session.gateway.blocks[blocks_before:],
                "returncode": None if result is None else result.returncode,
                "produced": bool(result is not None and result.returncode == 0 and result.stdout),
                "timed_out": timed_out is not None,
                "stderr": "" if result is None else result.stderr.decode("utf-8", "replace")[:200],
            }
            per_frame.append(entry)
            if not single_attempt:
                if image is not None:
                    frames.append(image)
            elif result is not None and result.returncode == 0 and result.stdout:
                frames.append(frame_image(result.stdout))
    finally:
        total_seconds = sum(item["seconds"] for item in per_frame)
        summary = {
            "frames": len(per_frame),
            "failures": sum(1 for item in per_frame
                            if item["returncode"] != 0 or not item["produced"]),
            "premature_end": sum(1 for item in per_frame if "ends prematurely" in item["stderr"]),
            "bytes": session.gateway.bytes_read,
            "setup_bytes": session.setup_bytes,
            "upstream_requests": session.gateway.upstream_requests,
            "range_requests": len(session.server.request_ranges),
            "ffmpeg_launches": len(launches),
            "seconds": round(total_seconds, 3),
            "transfer_error": session.server.transfer_error,
            "per_frame": per_frame,
        }
        vf.subprocess.run = real_run
        _restore_window(original)
        session.close()
    summary["phash"] = film_phash(frames) if frames else None
    return summary


def smallest_working_window(path: str, duration: float, timestamp: float,
                            ffmpeg: str, candidates: list[int]) -> dict:
    """The smallest response cap FFmpeg still decodes the frame under."""
    attempts = []
    for window in candidates:
        result = run_film(path, duration, window, ffmpeg, positions=[timestamp],
                          single_attempt=True)
        frame = result["per_frame"][0]
        attempts.append({
            "window": window,
            "bytes": result["bytes"],
            "requests": result["range_requests"],
            "ranges": frame["ranges"],
            "returncode": frame["returncode"],
            "produced": frame["produced"],
            "seconds": frame["seconds"],
            "stderr": frame["stderr"][:200],
        })
        if frame["returncode"] == 0 and frame["produced"]:
            return {"timestamp": timestamp, "window": window, "attempts": attempts}
    return {"timestamp": timestamp, "window": None, "attempts": attempts}


class _Caps:
    """Answer the first response (the header probe) and the seek responses apart."""

    def __init__(self, first: Optional[int], later: Optional[int]):
        self.first = first
        self.later = later
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.first if self.calls == 1 else self.later


def split_need(path: str, duration: float, timestamp: float, ffmpeg: str,
               caps: list[int]) -> dict:
    """Smallest cap that still lets FFmpeg finish, for the probe and for a seek."""
    result = {"timestamp": timestamp, "probe_window": None, "seek_window": None,
              "uncapped": None, "attempts": []}
    uncapped = run_film(path, duration, None, ffmpeg, positions=[timestamp],
                        single_attempt=True)
    result["uncapped"] = {"bytes": uncapped["bytes"],
                          "requests": uncapped["range_requests"],
                          "seconds": uncapped["per_frame"][0]["seconds"],
                          "failures": uncapped["failures"]}
    for kind in ("probe", "seek"):
        for cap in caps:
            caps_state = _Caps(cap, None) if kind == "probe" else _Caps(None, cap)
            outcome = run_film(path, duration, caps_state, ffmpeg, positions=[timestamp],
                               single_attempt=True)
            frame = outcome["per_frame"][0]
            ok = frame["returncode"] == 0 and frame["produced"]
            result["attempts"].append({
                "kind": kind, "window": cap, "bytes": outcome["bytes"],
                "requests": outcome["range_requests"], "ok": ok,
                "ranges": frame["ranges"], "stderr": frame["stderr"][:160],
            })
            if ok:
                result[f"{kind}_window"] = cap
                break
    return result


def _fmt_bytes(value: Optional[int]) -> str:
    if value is None:
        return "-"
    return f"{value / MIB:.2f} MiB"


def print_windows(results: list[dict]) -> None:
    print("| profile | position | window | ffmpeg | bytes | range requests | time | note | ranges |")
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for item in results:
        for attempt in item["attempts"]:
            ok = attempt["returncode"] == 0 and attempt["produced"]
            note = "ok" if ok else attempt["stderr"].replace("|", "/")[:60]
            ranges = " ".join(f"{start}-{end}" for start, end in attempt.get("ranges", []))
            print(f"| {item['profile']} | {item['timestamp']:.0f}s | "
                  f"{'-' if attempt['window'] is None else _fmt_bytes(attempt['window'])} | "
                  f"{attempt['returncode']} | {_fmt_bytes(attempt['bytes'])} | "
                  f"{attempt['requests']} | {attempt['seconds']:.2f}s | {note} | {ranges} |")


def print_splits(results: list[dict]) -> None:
    print("| profile | position | uncapped | min probe window | min seek window |")
    print("| --- | --- | --- | --- | --- |")
    for item in results:
        uncapped = item["uncapped"]
        print(f"| {item['profile']} | {item['timestamp']:.0f}s | "
              f"{_fmt_bytes(uncapped['bytes'])} / {uncapped['requests']} requests | "
              f"{'-' if item['probe_window'] is None else _fmt_bytes(item['probe_window'])} | "
              f"{'-' if item['seek_window'] is None else _fmt_bytes(item['seek_window'])} |")


def print_films(results: list[dict]) -> None:
    print("| profile | window | frames | errors | EOF | bytes | range requests | ffmpeg | time | pHash |")
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for item in results:
        print(f"| {item['profile']} | {'-' if item['window'] is None else _fmt_bytes(item['window'])} | "
              f"{item['frames']} | {item['failures']} | {item['premature_end']} | "
              f"{_fmt_bytes(item['bytes'])} | {item['range_requests']} | "
              f"{item.get('ffmpeg_launches', '-')} | "
              f"{item['seconds']:.1f}s | {item['phash']} |")


CANDIDATE_WINDOWS = (MIB, 2 * MIB, 3 * MIB, 4 * MIB, 6 * MIB, 8 * MIB, 12 * MIB,
                     16 * MIB, 32 * MIB, 64 * MIB, 128 * MIB)


class _LocalResolver:
    """``httpx`` for ``FingerprintBudget``: byte ranges from a local file."""

    TimeoutException = TimeoutError
    TransportError = OSError
    ReadTimeout = TimeoutError

    class _Response:
        def __init__(self, status_code: int, headers: dict, chunks: list):
            self.status_code = status_code
            self.headers = headers
            self.chunks = chunks

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"local resolver answered {self.status_code}")

        def iter_bytes(self):
            yield from self.chunks

    def __init__(self, path: str, bytes_per_second: Optional[int] = None):
        self.path = path
        self.size = os.path.getsize(path)
        self.ranges: list[tuple[int, int]] = []
        self.bytes_per_second = bytes_per_second
        self._served = 0
        self._started = time.monotonic()

    def _throttle(self, length: int) -> None:
        """Keep the local upstream at the rate a Telegram download would have."""
        if not self.bytes_per_second:
            return
        self._served += length
        ahead = self._served / self.bytes_per_second - (time.monotonic() - self._started)
        if ahead > 0:
            time.sleep(ahead)

    def stream(self, method: str, _url: str, *, headers=None, timeout=None):
        _ = timeout
        if method == "HEAD":
            return _LocalResolver._Response(200, {"content-length": str(self.size)}, [])
        start, end = (int(part) for part in (headers or {})["Range"].removeprefix("bytes=").split("-"))
        self.ranges.append((start, end))
        with open(self.path, "rb") as handle:
            handle.seek(start)
            data = handle.read(end - start + 1)
        self._throttle(len(data))
        return _LocalResolver._Response(
            206, {"content-range": f"bytes {start}-{end}/{self.size}"}, [data])


def run_phash(path: str, duration: float, ffmpeg: str, variant=None,
              bytes_per_second: Optional[int] = None) -> dict:
    """One complete ``telegram_phash`` attempt against the local resolver."""
    _ = ffmpeg
    from sync import video_fingerprints as vf

    resolver = _LocalResolver(path, bytes_per_second)
    original = vf.httpx
    vf.httpx = resolver
    started = time.monotonic()
    try:
        phash, bytes_read, *_rest = vf.telegram_phash(
            "telegram:-100:1:42", int(duration), byte_budget=1024 * MIB,
            resolver_url="http://local.invalid", variant=variant,
        )
    finally:
        vf.httpx = original
    return {"phash": phash, "bytes": bytes_read,
            "upstream_ranges": len(resolver.ranges),
            "seconds": round(time.monotonic() - started, 3)}


def profile_results(mode: str, name: str, path: str, duration: float, ffmpeg: str,
                    windows: list, fractions: list,
                    bytes_per_second: Optional[int] = None) -> list[dict]:
    """Measure one profile in the chosen mode."""
    results = []
    if mode == "phash":
        summary = run_phash(path, duration, ffmpeg, bytes_per_second=bytes_per_second)
        summary["profile"] = name
        return [summary]
    if mode == "film":
        for window in windows:
            summary = run_film(path, duration, window, ffmpeg)
            summary["profile"] = name
            summary["window"] = window
            results.append(summary)
        return results
    candidates = sorted({*(window for window in windows if window is not None),
                         *CANDIDATE_WINDOWS})
    for fraction in fractions:
        timestamp = round(fraction * duration, 3)
        if mode == "split":
            item = split_need(path, duration, timestamp, ffmpeg, candidates)
        else:
            item = smallest_working_window(path, duration, timestamp, ffmpeg, candidates)
        item["profile"] = name
        results.append(item)
    return results


def print_phash(results: list[dict]) -> None:
    print("| profile | pHash | bytes | resolver requests | time |")
    print("| --- | --- | --- | --- | --- |")
    for item in results:
        print(f"| {item['profile']} | {item['phash']} | {_fmt_bytes(item['bytes'])} | "
              f"{item['upstream_ranges']} | {item['seconds']:.1f}s |")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=["phash", "windows", "split", "film"])
    parser.add_argument("--media-dir", default="/tmp/phash-probe")
    parser.add_argument("--profiles", default=",".join(PROFILES))
    parser.add_argument("--windows", default="unset,8,32,64")
    parser.add_argument("--positions", default="0.05,0.5,0.95")
    parser.add_argument("--json")
    parser.add_argument("--faststart", action="store_true")
    parser.add_argument("--rate-mib", type=float,
                        help="phash mode: pace the local upstream, e.g. 2 for 2 MiB/s")
    parser.add_argument("--legacy", action="store_true",
                        help="serve open-ended requests to EOF, as 0.6.54+ did")
    options = parser.parse_args(argv)

    import shutil

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("ffmpeg is required")
    windows = [None if value == "unset" else int(float(value) * MIB)
               for value in options.windows.split(",")]
    fractions = [float(value) for value in options.positions.split(",")]
    saved = _legacy_patch() if options.legacy and options.mode != "windows" else None
    results = []
    try:
        for name in options.profiles.split(","):
            path = build_media(options.media_dir, name, faststart=options.faststart)
            duration = float(PROFILES[name]["duration"])
            size = os.path.getsize(path)
            print(f"# {name}: {_fmt_bytes(size)} {PROFILES[name]['size']} "
                  f"{size / duration / 1024:.0f} KiB/s", file=sys.stderr)
            results.extend(profile_results(
                options.mode, name, path, duration, ffmpeg, windows, fractions,
                bytes_per_second=None if not options.rate_mib else int(options.rate_mib * MIB)))
    finally:
        if saved is not None:
            _legacy_restore(saved)
    {"phash": print_phash, "windows": print_windows, "split": print_splits,
     "film": print_films}[options.mode](results)
    if options.json:
        with open(options.json, "w", encoding="utf-8") as handle:
            json.dump(results, handle, indent=1)
    print(f"# cached media in {shlex.quote(options.media_dir)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
