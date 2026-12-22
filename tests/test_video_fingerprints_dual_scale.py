"""Tests for Stage 5 dual-scale pHash + ML frame extraction."""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import resolver.phash_subprocess_entry as phash_subprocess_entry
import resolver.phash_worker as phash_worker
import sync.video_fingerprints as video_fingerprints
import sync.video_fingerprints as vf

try:
    from tests.test_video_fingerprints_serving import (
        PREFETCH,
        Completed,
        FingerprintHarness,
        argument,
        frame_payload,
    )
except ImportError:
    from test_video_fingerprints_serving import (
        PREFETCH,
        Completed,
        FingerprintHarness,
        argument,
        frame_payload,
    )


def _make_test_mp4(path: Path, width: int = 1280, height: int = 720, duration: int = 4) -> bytes:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=15",
            "-t", str(duration), "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(path),
        ],
        check=True,
    )
    return path.read_bytes()


class _LocalMp4Resolver:
    """In-memory range resolver backed by real MP4 bytes."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.requests: list[tuple[str, str | None]] = []

    def stream(self, method: str, _url: str, *, headers: dict | None = None, timeout: float = 15.0):
        _ = timeout
        range_header = (headers or {}).get("Range")
        self.requests.append((method, range_header))
        if method == "HEAD":
            return _BytesResponse(200, {"content-length": str(len(self.data))}, [])
        assert range_header and range_header.startswith("bytes=")
        start_s, end_s = range_header[6:].split("-", 1)
        start, end = int(start_s), int(end_s)
        chunk = self.data[start:end + 1]
        return _BytesResponse(
            206,
            {"content-range": f"bytes {start}-{end}/{len(self.data)}"},
            [chunk],
        )


class _BytesResponse:
    def __init__(self, status_code: int, headers: dict[str, str], chunks: list[bytes]) -> None:
        self.status_code = status_code
        self.headers = headers
        self._chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_bytes(self):
        yield from self._chunks


class TestDualScaleHarness(FingerprintHarness):
    def test_disabled_mode_uses_exact_legacy_160px_ffmpeg_command(self):
        digest = self.phash()

        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        self.assertEqual(len(self.subprocess.calls), 25)
        first_argv = self.subprocess.calls[0][0]
        self.assertIn("-vf", first_argv)
        self.assertEqual(argument(first_argv, "-vf"), "scale=160:-2")
        self.assertNotIn("-filter_complex", first_argv)

    def test_ml_buffer_limit_skips_extra_frames_without_blocking_phash(self):
        ml_root = self.root / "ml-buffer"
        ml_root.mkdir()
        seen_frames: list[dict] = []
        stats_seen: list[dict] = []

        original_run = self.subprocess.run

        def fake_dual_run(argv, **kwargs):
            if "-filter_complex" in argv:
                ml_path = Path(argv[-1])
                ml_path.write_bytes(b"X" * 1000)
                return Completed(stdout=frame_payload())
            return original_run(argv, **kwargs)

        self.subprocess.run = fake_dual_run
        digest = self.phash(
            ml_frames_dir=str(ml_root),
            ml_frame_width=960,
            ml_max_bytes=3500,
            ml_max_frames=25,
            ml_frame_callback=seen_frames.extend,
            ml_stats_sink=stats_seen.append,
        )

        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        self.assertEqual(len(seen_frames), 3)
        self.assertEqual(stats_seen[0]["frames"], 3)
        self.assertEqual(stats_seen[0]["bytes"], 3000)
        self.assertEqual(stats_seen[0]["skipped"], 22)
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_ml_callback_exception_does_not_fail_phash_or_redownload(self):
        ml_root = self.root / "ml-callback-err"
        ml_root.mkdir()

        def fake_dual_run(argv, **kwargs):
            if "-filter_complex" in argv:
                Path(argv[-1]).write_bytes(b"J" * 500)
                return Completed(stdout=frame_payload())
            return Completed(stdout=frame_payload())

        def broken_ml(_frames):
            raise RuntimeError("ML model crashed")

        self.subprocess.run = fake_dual_run
        stats_seen: list[dict] = []
        digest = self.phash(
            ml_frames_dir=str(ml_root),
            ml_frame_callback=broken_ml,
            ml_stats_sink=stats_seen.append,
        )

        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        self.assertEqual(stats_seen[0]["error"], "RuntimeError")
        self.assertEqual(len(self.resolver.requests), 2)
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_extra_samples_add_a_frame_between_each_phash_position(self):
        ml_root = self.root / "ml-extra"
        ml_root.mkdir()
        seen: list[dict] = []
        extra_seeks: list[float] = []

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                Path(argv[-1]).write_bytes(b"X" * 1000)
                return Completed(stdout=frame_payload())
            if str(argv[-1]).endswith("x.jpg"):
                extra_seeks.append(float(argument(argv, "-ss")))
                Path(argv[-1]).write_bytes(b"X" * 500)
                return Completed()
            return Completed(stdout=frame_payload())

        self.subprocess.run = fake_run
        digest = self.phash(ml_frames_dir=str(ml_root), ml_max_frames=50,
                            ml_extra_samples=1, ml_frame_callback=seen.extend)

        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        self.assertEqual(len(seen), 49, "25 pHash positions plus 24 between them")
        sample = self.sample_times()
        self.assertAlmostEqual(extra_seeks[0], (sample[0] + sample[1]) / 2.0, places=3)
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_kept_frames_left_a_manifest_for_the_analysis_process(self):
        ml_root = self.root / "ml-keep"
        ml_root.mkdir()

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                Path(argv[-1]).write_bytes(b"X" * 1000)
                return Completed(stdout=frame_payload())
            return Completed(stdout=frame_payload())

        self.subprocess.run = fake_run
        digest = self.phash(ml_frames_dir=str(ml_root), ml_keep_frames=True)

        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        manifest_path = ml_root / "manifest.json"
        self.assertTrue(manifest_path.is_file(),
                        "the frames stay in the directory the caller handed over")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["frames"]), 25)
        self.assertTrue(all(Path(frame["path"]).is_file() for frame in manifest["frames"]))
        shutil.rmtree(ml_root, ignore_errors=True)

    def test_a_failed_extra_frame_never_fails_the_fingerprint(self):
        ml_root = self.root / "ml-extra-fail"
        ml_root.mkdir()
        seen: list[dict] = []

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                Path(argv[-1]).write_bytes(b"X" * 1000)
                return Completed(stdout=frame_payload())
            if str(argv[-1]).endswith("x.jpg"):
                return Completed(returncode=1, stderr=b"seek failed")
            return Completed(stdout=frame_payload())

        self.subprocess.run = fake_run
        digest = self.phash(ml_frames_dir=str(ml_root), ml_max_frames=50,
                            ml_extra_samples=1, ml_frame_callback=seen.extend)

        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        self.assertEqual(len(seen), 25, "a lost extra frame is counted, not fatal")
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_a_failed_split_graph_keeps_the_ml_frames(self):
        """One broken graph must not cost the film its faces.

        The ranges are already cached, so the pHash frame is decoded alone and the
        ML frame is decoded alone: one extra decode, no extra transfer, and the
        analysis still has material.
        """
        ml_root = self.root / "ml-split-fail"
        ml_root.mkdir()
        call_modes: list[str] = []

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                call_modes.append("split")
                Path(argv[-1]).write_bytes(b"partial")
                return Completed(returncode=1, stderr=b"mjpeg write error")
            if argv[-1] == "pipe:1":
                call_modes.append("legacy")
                return Completed(stdout=frame_payload())
            call_modes.append("ml_only")
            Path(argv[-1]).write_bytes(b"\xff\xd8frame\xff\xd9")
            return Completed(stdout=b"")

        self.subprocess.run = fake_run
        stats_seen: list[dict] = []
        frames_seen: list[list] = []
        digest = self.phash(ml_frames_dir=str(ml_root), ml_stats_sink=stats_seen.append,
                            ml_frame_callback=frames_seen.append)

        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        self.assertEqual(call_modes[0], "split", "the split graph is tried first")
        self.assertEqual(call_modes.count("split"), 2, "disabled after two consecutive failures")
        self.assertEqual(call_modes[:6], ["split", "ml_only", "legacy", "split", "ml_only", "legacy"])
        self.assertEqual(call_modes.count("legacy"), 25, "every pHash frame is decoded alone")
        self.assertEqual(call_modes.count("ml_only"), 25, "every ML frame is decoded alone")
        self.assertEqual(len(frames_seen[0]), 25, "the analysis keeps its material")
        self.assertEqual(len({f["index"] for f in frames_seen[0]}), 25, "no duplicate frame indices")
        self.assertEqual(stats_seen[0]["error"], "split_fallback")
        self.assertEqual(stats_seen[0]["error_detail"], "mjpeg write error")
        self.assertEqual(len(self.resolver.requests), 2)
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_single_split_failure_at_frame_zero_keeps_split_for_next_frames(self):
        ml_root = self.root / "ml-split-once"
        ml_root.mkdir()
        call_modes: list[str] = []
        split_attempt = {"n": 0}

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                idx = split_attempt["n"]
                split_attempt["n"] += 1
                call_modes.append("split")
                if idx == 0:
                    Path(argv[-1]).write_bytes(b"partial")
                    return Completed(returncode=1, stderr=b"transient I/O error")
                Path(argv[-1]).write_bytes(b"\xff\xd8frame\xff\xd9")
                return Completed(stdout=frame_payload())
            if argv[-1] == "pipe:1":
                call_modes.append("legacy")
                return Completed(stdout=frame_payload())
            call_modes.append("ml_only")
            Path(argv[-1]).write_bytes(b"\xff\xd8frame\xff\xd9")
            return Completed(stdout=b"")

        self.subprocess.run = fake_run
        stats_seen: list[dict] = []
        frames_seen: list[list] = []
        with self.assertLogs(self.module.logger.name, level="WARNING") as logs:
            digest = self.phash(ml_frames_dir=str(ml_root), ml_stats_sink=stats_seen.append,
                                ml_frame_callback=frames_seen.append)

        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        self.assertEqual(call_modes[:4], ["split", "ml_only", "legacy", "split"])
        self.assertEqual(call_modes.count("split"), 25)
        self.assertEqual(call_modes.count("ml_only"), 1)
        self.assertEqual(call_modes.count("legacy"), 1)
        self.assertEqual(len(frames_seen[0]), 25)
        self.assertEqual([f["index"] for f in frames_seen[0]], list(range(25)))
        self.assertEqual(stats_seen[0]["error"], "split_fallback")
        log_text = "\n".join(logs.output)
        self.assertIn("keeping split enabled (1/2 consecutive failures)", log_text)
        self.assertNotIn("disabling split", log_text)
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_alternating_split_failures_reset_counter_and_retry_every_frame(self):
        ml_root = self.root / "ml-split-alt"
        ml_root.mkdir()
        call_modes: list[str] = []
        split_attempt = {"n": 0}

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                idx = split_attempt["n"]
                split_attempt["n"] += 1
                call_modes.append("split")
                if idx in {0, 2}:
                    Path(argv[-1]).write_bytes(b"partial")
                    return Completed(returncode=1, stderr=b"transient split error")
                Path(argv[-1]).write_bytes(b"\xff\xd8frame\xff\xd9")
                return Completed(stdout=frame_payload())
            if argv[-1] == "pipe:1":
                call_modes.append("legacy")
                return Completed(stdout=frame_payload())
            call_modes.append("ml_only")
            Path(argv[-1]).write_bytes(b"\xff\xd8frame\xff\xd9")
            return Completed(stdout=b"")

        self.subprocess.run = fake_run
        frames_seen: list[list] = []
        stats_seen: list[dict] = []
        with self.assertLogs(self.module.logger.name, level="WARNING") as logs:
            digest = self.phash(ml_frames_dir=str(ml_root), ml_stats_sink=stats_seen.append,
                                ml_frame_callback=frames_seen.append)

        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        self.assertEqual(call_modes[:8], ["split", "ml_only", "legacy", "split", "split", "ml_only", "legacy", "split"])
        self.assertEqual(call_modes.count("split"), 25)
        self.assertEqual(call_modes.count("ml_only"), 2)
        self.assertEqual(call_modes.count("legacy"), 2)
        self.assertEqual([f["index"] for f in frames_seen[0]], list(range(25)))
        self.assertEqual(stats_seen[0]["error"], "split_fallback")
        log_text = "\n".join(logs.output)
        self.assertEqual(log_text.count("keeping split enabled (1/2 consecutive failures)"), 2)
        self.assertNotIn("disabling split", log_text)
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_two_consecutive_split_failures_disable_split_and_new_film_starts_fresh(self):
        ml_root = self.root / "ml-split-two-films"
        ml_root.mkdir()
        film1_modes: list[str] = []
        film2_modes: list[str] = []
        active_modes = film1_modes
        fail_split = {"on": True}

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                active_modes.append("split")
                if fail_split["on"]:
                    Path(argv[-1]).write_bytes(b"partial")
                    return Completed(returncode=1, stderr=b"broken graph")
                Path(argv[-1]).write_bytes(b"\xff\xd8frame\xff\xd9")
                return Completed(stdout=frame_payload())
            if argv[-1] == "pipe:1":
                active_modes.append("legacy")
                return Completed(stdout=frame_payload())
            active_modes.append("ml_only")
            Path(argv[-1]).write_bytes(b"\xff\xd8frame\xff\xd9")
            return Completed(stdout=b"")

        self.subprocess.run = fake_run
        frames_1: list[list] = []
        with self.assertLogs(self.module.logger.name, level="WARNING") as logs:
            self.phash(ml_frames_dir=str(ml_root), ml_frame_callback=frames_1.append)

        self.assertEqual(film1_modes.count("split"), 2)
        self.assertEqual(film1_modes.count("ml_only"), 25)
        self.assertEqual(film1_modes.count("legacy"), 25)
        self.assertEqual([f["index"] for f in frames_1[0]], list(range(25)))
        log_text = "\n".join(logs.output)
        self.assertIn("keeping split enabled (1/2 consecutive failures)", log_text)
        self.assertIn("disabling split for the rest of this film (2/2 consecutive failures)", log_text)

        # Second film must start fresh with split=True and split_failures=0
        active_modes = film2_modes
        fail_split["on"] = False
        frames_2: list[list] = []
        stats_2: list[dict] = []
        self.phash(ml_frames_dir=str(ml_root), ml_stats_sink=stats_2.append,
                   ml_frame_callback=frames_2.append)
        self.assertEqual(film2_modes.count("split"), 25)
        self.assertEqual(film2_modes.count("ml_only"), 0)
        self.assertEqual(film2_modes.count("legacy"), 0)
        self.assertEqual([f["index"] for f in frames_2[0]], list(range(25)))
        self.assertIsNone(stats_2[0].get("error"))
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_split_empty_stdout_counts_toward_threshold_and_buffer_skip_does_not_reset(self):
        ml_root = self.root / "ml-split-empty"
        ml_root.mkdir()
        call_modes: list[str] = []

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                call_modes.append("split")
                Path(argv[-1]).write_bytes(b"partial")
                return Completed(returncode=0, stdout=b"", stderr=b"empty output")
            if argv[-1] == "pipe:1":
                call_modes.append("legacy")
                return Completed(stdout=frame_payload())
            call_modes.append("ml_only")
            Path(argv[-1]).write_bytes(b"\xff\xd8frame\xff\xd9")
            return Completed(stdout=b"")

        self.subprocess.run = fake_run
        stats_seen: list[dict] = []
        with self.assertLogs(self.module.logger.name, level="WARNING") as logs:
            self.phash(ml_frames_dir=str(ml_root), ml_stats_sink=stats_seen.append)
        self.assertEqual(call_modes.count("split"), 2)
        self.assertIn("disabling split for the rest of this film (2/2 consecutive failures)", "\n".join(logs.output))
        self.assertEqual(stats_seen[0]["error"], "split_fallback")
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_no_split_failures_runs_zero_extra_decodes(self):
        ml_root = self.root / "ml-split-clean"
        ml_root.mkdir()
        call_modes: list[str] = []

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                call_modes.append("split")
                Path(argv[-1]).write_bytes(b"\xff\xd8frame\xff\xd9")
                return Completed(stdout=frame_payload())
            call_modes.append("other")
            return Completed(stdout=frame_payload())

        self.subprocess.run = fake_run
        stats_seen: list[dict] = []
        frames_seen: list[list] = []
        digest = self.phash(ml_frames_dir=str(ml_root), ml_stats_sink=stats_seen.append,
                            ml_frame_callback=frames_seen.append)
        self.assertEqual(digest, ("1234567890abcdef", PREFETCH))
        self.assertEqual(call_modes.count("split"), 25)
        self.assertEqual(call_modes.count("other"), 0)
        self.assertEqual(len(frames_seen[0]), 25)
        self.assertIsNone(stats_seen[0].get("error"))
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_split_transfer_error_and_timeout_propagate_without_fallback(self):
        ml_root = self.root / "ml-split-errors"
        ml_root.mkdir()

        # 1. TimeoutExpired -> TimeoutError without fallback
        timeout_modes: list[str] = []

        def timeout_run(argv, **kwargs):
            if "-filter_complex" in argv:
                timeout_modes.append("split")
                Path(argv[-1]).write_bytes(b"partial")
                raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=1)
            timeout_modes.append("fallback")
            return Completed(stdout=frame_payload())

        self.subprocess.run = timeout_run
        with self.assertRaises(TimeoutError):
            self.phash(ml_frames_dir=str(ml_root))
        self.assertEqual(timeout_modes, ["split"])
        self.assertEqual(list(ml_root.iterdir()), [])

        # 2. Transfer error -> propagates without fallback
        transfer_modes: list[str] = []

        def transfer_run(argv, **kwargs):
            if "-filter_complex" in argv:
                transfer_modes.append("split")
                Path(argv[-1]).write_bytes(b"partial")
                return Completed(returncode=1, stderr=b"connection reset")
            transfer_modes.append("fallback")
            return Completed(stdout=frame_payload())

        orig_helper = self.module._extract_sample_frame_dual

        def failing_transfer_dual(ffmpeg, video_url, timestamp, deadline, budget, server, image_module, index, ml_state):
            server.transfer_error = RuntimeError("stream transfer failed")
            try:
                return orig_helper(ffmpeg, video_url, timestamp, deadline, budget, server, image_module, index, ml_state)
            finally:
                server.transfer_error = None

        self.subprocess.run = transfer_run
        with patch.object(self.module, "_extract_sample_frame_dual", side_effect=failing_transfer_dual):
            with self.assertRaises(RuntimeError):
                self.phash(ml_frames_dir=str(ml_root))
        self.assertEqual(transfer_modes, ["split"])
        self.assertEqual(list(ml_root.iterdir()), [])

    def test_a_split_failure_logs_the_reason_without_the_stream_url(self):
        ml_root = self.root / "ml-split-url"
        ml_root.mkdir()

        def fake_run(argv, **kwargs):
            if "-filter_complex" in argv:
                Path(argv[-1]).write_bytes(b"partial")
                return Completed(returncode=1, stderr=(
                    b"[mjpeg @ 0x1] write error: Broken pipe\n"
                    b"https://cdn.example.invalid/secret-token/stream.mp4: Invalid data found\n"))
            return Completed(stdout=frame_payload())

        self.subprocess.run = fake_run
        with self.assertLogs(self.module.logger.name, level="WARNING") as logs:
            self.phash(ml_frames_dir=str(ml_root))

        message = "\n".join(logs.output)
        self.assertIn("Invalid data found", message)
        self.assertIn("<url>", message)
        self.assertNotIn("secret-token", message)
        self.assertIn("keeping split enabled (1/2 consecutive failures)", message)
        self.assertIn("disabling split for the rest of this film (2/2 consecutive failures)", message)

    def test_temp_dir_cleaned_up_when_budget_exhausted_or_error_raised(self):
        ml_root = self.root / "ml-cleanup-err"
        ml_root.mkdir()

        def failing_run(argv, **kwargs):
            if "-filter_complex" in argv:
                Path(argv[-1]).write_bytes(b"temp")
            return Completed(returncode=1, stderr=b"boom")

        self.subprocess.run = failing_run
        with self.assertRaises(RuntimeError):
            self.phash(ml_frames_dir=str(ml_root))

        self.assertEqual(list(ml_root.iterdir()), [])


class TestDualScaleRealFfmpeg(unittest.TestCase):
    """Real FFmpeg tests verifying pHash identity, widths 640/960, no upscaling, and SIGTERM cleanup."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="dual_scale_real_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger_path = self.root / "daily-usage.json"

    def _run_real_phash(self, mp4_bytes: bytes, **kwargs):
        resolver = _LocalMp4Resolver(mp4_bytes)
        with patch.dict(os.environ, {
            "TELEGRAM_FINGERPRINT_USAGE_PATH": str(self.ledger_path),
            "TELEGRAM_FINGERPRINT_MAX_BYTES_PER_SECOND": "100000000",
        }):
            orig_init = video_fingerprints.FingerprintBudget.__init__

            def patched_init(budget_self, *a, **kw):
                orig_init(budget_self, *a, **kw)
                budget_self.http_client = resolver

            with patch.object(video_fingerprints.FingerprintBudget, "__init__", patched_init):
                return video_fingerprints.telegram_phash(
                    "telegram:-100:1:99",
                    4,
                    variant=None,
                    **kwargs,
                ), resolver

    def test_phash_identical_across_disabled_640_and_960_and_no_upscaling(self):
        hd_bytes = _make_test_mp4(self.root / "hd.mp4", width=1280, height=720, duration=4)
        sd_bytes = _make_test_mp4(self.root / "sd.mp4", width=374, height=280, duration=4)

        (base_fp, base_bytes), _ = self._run_real_phash(hd_bytes)

        for width in (640, 960):
            ml_dir = self.root / f"ml-{width}"
            ml_dir.mkdir()
            captured_sizes: list[tuple[int, int]] = []

            def inspect_frames(frames, out=captured_sizes):
                for frame in frames:
                    with Image.open(frame["path"]) as im:
                        out.append(im.size)

            (split_fp, split_bytes), _ = self._run_real_phash(
                hd_bytes,
                ml_frames_dir=str(ml_dir),
                ml_frame_width=width,
                ml_frame_callback=inspect_frames,
            )
            self.assertEqual(split_fp, base_fp)
            self.assertEqual(split_bytes, base_bytes)
            self.assertEqual(len(captured_sizes), 25)
            self.assertTrue(all(w == width for w, _ in captured_sizes))
            self.assertEqual(list(ml_dir.iterdir()), [])

        # SD clip (374px) must not be upscaled when width=960
        sd_base, _ = self._run_real_phash(sd_bytes)
        sd_ml_dir = self.root / "ml-sd"
        sd_ml_dir.mkdir()
        sd_sizes: list[tuple[int, int]] = []
        def inspect_sd(frames):
            for frame in frames:
                with Image.open(frame["path"]) as im:
                    sd_sizes.append(im.size)

        sd_split, _ = self._run_real_phash(
            sd_bytes,
            ml_frames_dir=str(sd_ml_dir),
            ml_frame_width=960,
            ml_frame_callback=inspect_sd,
        )
        self.assertEqual(sd_split[0], sd_base[0])
        self.assertEqual(len(sd_sizes), 25)
        self.assertTrue(all(w == 374 for w, _ in sd_sizes))
        self.assertEqual(list(sd_ml_dir.iterdir()), [])

    def test_the_ml_buffer_accepts_two_frames_per_phash_position(self):
        with tempfile.TemporaryDirectory() as root:
            state = vf._prepare_ml_state(root, 960, 1024 * 1024, 50, 1)
            try:
                self.assertEqual(state.max_frames, 50)
                self.assertEqual(state.extra_samples, 1)
                self.assertEqual(vf._prepare_ml_state(root, 960, 1024, 50, 9).extra_samples, 1)
                self.assertEqual(vf._prepare_ml_state(root, 960, 1024, 50).extra_samples, 0)
            finally:
                shutil.rmtree(state.dir, ignore_errors=True)

    def test_sigterm_cleans_up_temp_ml_directory(self):
        ml_dir = self.root / "sigterm-ml"
        ml_dir.mkdir()
        marker = self.root / "ready.marker"
        script = f"""
import os, signal, time
from pathlib import Path
import sync.video_fingerprints as vf

def _sigterm(_s, _f):
    vf.cleanup_active_ml_dirs()
    raise SystemExit(143)

signal.signal(signal.SIGTERM, _sigterm)
state = vf._prepare_ml_state({str(ml_dir)!r}, 960, 1024 * 1024, 25)
Path(state.dir, "frame_00.jpg").write_bytes(b"abc")
Path({str(marker)!r}).write_text(state.dir)
time.sleep(30)
"""
        proc = subprocess.Popen([sys.executable, "-c", script])
        try:
            deadline = time.monotonic() + 5.0
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists())
            job_dir = Path(marker.read_text())
            self.assertTrue(job_dir.exists())
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            self.assertEqual(rc, 143)
            self.assertFalse(job_dir.exists())
            self.assertEqual(list(ml_dir.iterdir()), [])
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


class TestDualScaleWorkerIntegration(unittest.TestCase):
    def test_worker_disabled_by_default_and_cleans_up_when_enabled(self):
        job = {
            "id": "p-ml-1",
            "video_id": "telegram:-100:1:7",
            "duration_us": 120_000_000,
            "algorithm_version": "v2",
            "decoder_profile": "prof",
            "job_kind": "combined",
        }
        with tempfile.TemporaryDirectory() as tmp_ml:
            # Default: disabled
            with patch.dict(os.environ, {"PHASH_ML_FRAMES_DIR": tmp_ml}, clear=False):
                os.environ.pop("PHASH_ML_FRAMES_ENABLED", None)
                ml_payload, job_dir = phash_worker._ml_frames_settings("combined")
                self.assertEqual(ml_payload, {})
                self.assertIsNone(job_dir)

            # Enabled + timeout cleanup
            with patch.dict(os.environ, {
                "PHASH_ML_FRAMES_ENABLED": "true",
                "PHASH_ML_FRAMES_DIR": tmp_ml,
                "PHASH_ML_FRAME_WIDTH": "640",
            }):
                class _TimeoutProc:
                    pid = 999999

                    def communicate(self, *_a, **_kw):
                        if getattr(self, "_called", False):
                            return ("", "")
                        self._called = True
                        raise subprocess.TimeoutExpired(cmd="sub", timeout=1)

                with patch("resolver.phash_worker.subprocess.Popen", return_value=_TimeoutProc()), \
                     patch("resolver.phash_worker.os.killpg"):
                    res = phash_worker._compute(job)
                self.assertEqual(res, {"ok": False, "error_code": "timeout", "retryable": True})
                self.assertEqual(os.listdir(tmp_ml), [])

    def test_subprocess_entry_forwards_ml_kwargs_when_present(self):
        payload = {
            "video_id": "telegram:-100:1:7",
            "duration_us": 120_000_000,
            "byte_budget": 50_000_000,
            "timeout_seconds": 30,
            "cache_dir": "/tmp/cache",
            "cache_id": "cache-123",
            "job_kind": "combined",
            "playback_bytes_per_second": 500_000,
            "idle_bytes_per_second": 2_000_000,
            "ml_frames_dir": "/tmp/ml-job",
            "ml_frame_width": 640,
            "ml_max_bytes": 10_000_000,
            "ml_max_frames": 50,
            "ml_extra_samples": 1,
        }
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
             patch("sys.stdout", new_callable=io.StringIO), \
             patch("resolver.phash_subprocess_entry.telegram_phash") as mock_phash, \
             patch("resolver.phash_subprocess_entry.signal.signal"):
            mock_phash.return_value = ("fp", 123, b"thumb")
            phash_subprocess_entry.main()
            kw = mock_phash.call_args[1]
            self.assertEqual(kw["ml_frames_dir"], "/tmp/ml-job")
            self.assertEqual(kw["ml_frame_width"], 640)
            self.assertEqual(kw["ml_max_bytes"], 10_000_000)
            self.assertEqual(kw["ml_max_frames"], 50)
            self.assertEqual(kw["ml_extra_samples"], 1)


if __name__ == "__main__":
    unittest.main()
