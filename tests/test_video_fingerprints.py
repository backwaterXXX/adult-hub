import os
import subprocess
import threading
import time
import unittest
import sys
import tempfile
import types
from io import BytesIO
from unittest import mock

import httpx
from PIL import Image

import sync.video_fingerprints as video_fingerprints
from sync.video_fingerprints import (
    BLOCK_TIMEOUT_SECONDS,
    MAX_BLOCK_ATTEMPTS,
    MAX_BLOCK_TIMEOUT_SECONDS,
    FRAME_WINDOW_SCALES,
    MAX_PREFETCH_BYTES,
    MIN_BLOCK_TIMEOUT_SECONDS,
    MIN_PREFETCH_BYTES,
    PREFETCH_BYTES,
    FingerprintBudget,
    RangeBlockError,
    _stash_phash,
    _stash_sample_times,
    block_attempts,
    block_timeout_seconds,
    prefetch_bytes,
)
from sync.fingerprint_mp4 import _FaststartMP4, _top_level_layout


class TestVideoFingerprints(unittest.TestCase):
    def test_sample_times_match_stash_positions(self):
        samples = _stash_sample_times(2432.0)
        self.assertEqual(len(samples), 25)
        self.assertEqual(samples[0], 121.60000000000001)
        self.assertAlmostEqual(samples[1] - samples[0], 87.552)
        self.assertAlmostEqual(samples[-1], 2222.848)

    def test_front_loaded_moov_larger_than_probe_is_passthrough(self):
        total_size = 200_000
        moov_size = 100_000
        prefix = (
            (16).to_bytes(4, "big") + b"ftyp" + b"isom0000"
            + (8).to_bytes(4, "big") + b"free"
            + moov_size.to_bytes(4, "big") + b"moov"
        )

        class Budget:
            def __init__(self):
                self.total_size = total_size
                self.bytes_read = 0
                self.fetches = []

            def fetch(self, start, end):
                self.fetches.append((start, end))
                data = bytearray(end - start + 1)
                data[:len(prefix)] = prefix
                return end, bytes(data)

        self.assertEqual(_top_level_layout(prefix), (24, (24, moov_size)))
        budget = Budget()
        virtual = _FaststartMP4(budget)
        self.assertTrue(virtual.passthrough)
        self.assertEqual(budget.fetches, [(0, 65_535)])
        _, passthrough = virtual.fetch(0, 31)
        self.assertEqual(passthrough[:len(prefix)], prefix)

    def test_padding_atom_larger_than_probe_skips_to_mdat(self):
        total_size = 500_000
        free_size = 100_000
        mdat_offset = 16 + free_size

        class Budget:
            def __init__(self):
                self.total_size = total_size
                self.bytes_read = 0
                self.fetches = []

            def fetch(self, start, end):
                self.fetches.append((start, end))
                buf = bytearray(end - start + 1)
                if start == 0:
                    prefix = (16).to_bytes(4, "big") + b"ftyp" + b"isom0000" + free_size.to_bytes(4, "big") + b"free"
                    buf[:len(prefix)] = prefix
                if start <= mdat_offset <= end:
                    rel = mdat_offset - start
                    buf[rel:rel + 8] = (200_000).to_bytes(4, "big") + b"mdat"
                return end, bytes(buf)

        budget = Budget()
        offset, front_moov = _top_level_layout(budget.fetch(0, 65_535)[1], budget)
        self.assertEqual(offset, mdat_offset)
        self.assertIsNone(front_moov)

    def test_rejects_front_loaded_moov_that_consumes_whole_file(self):
        class Budget:
            total_size = 10_000

            def fetch(self, start, end):
                data = (16).to_bytes(4, "big") + b"ftyp" + b"isom0000"
                data += (9_984).to_bytes(4, "big") + b"moov"
                return end, data.ljust(end - start + 1, b"\0")

        with self.assertRaisesRegex(ValueError, "Invalid front-loaded MP4 moov atom"):
            _FaststartMP4(Budget())

    def test_phash_uses_the_pinned_stash_implementation(self):
        package = types.ModuleType("stash_phash")
        implementation = types.ModuleType("stash_phash.phash")
        implementation.perception_hash = mock.Mock(return_value=0x1234567890ABCDEF)
        package.phash = implementation
        image = Image.new("RGBA", (800, 450), (10, 20, 30, 255))
        with mock.patch.dict(sys.modules, {
            "stash_phash": package, "stash_phash.phash": implementation,
        }):
            self.assertEqual(_stash_phash(image), "1234567890abcdef")
        implementation.perception_hash.assert_called_once_with(image)


    def test_prefetch_block_batches_a_playback_read_into_one_request(self):
        """A block of a few MiB turns ~160 Telegram round trips for a film into a handful."""
        self.assertGreaterEqual(PREFETCH_BYTES, 1024 * 1024)

        class Response:
            status_code = 206

            def __init__(self, start, end, total):
                self.headers = {"content-range": f"bytes {start}-{end}/{total}"}
                self.data = b"\0" * (end - start + 1)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def iter_bytes(self):
                yield self.data

        class Client:
            def __init__(self):
                self.ranges = []

            def stream(self, _method, _url, *, headers, timeout):
                start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
                self.ranges.append((start, end))
                return Response(start, end, PREFETCH_BYTES * 2)

        budget = FingerprintBudget("telegram:-1001234567890:42:999", budget=PREFETCH_BYTES * 2)
        budget.total_size = PREFETCH_BYTES * 2
        client = Client()
        budget.http_client = client

        # One playback-sized read must not become a request per 64 KiB.
        budget.fetch(0, 1024 * 1024 - 1)
        self.assertEqual(client.ranges, [(0, PREFETCH_BYTES - 1)])

    def test_prefetch_block_is_tunable_and_clamped(self):
        with mock.patch.dict("os.environ", {"PHASH_PREFETCH_BYTES": "2097152"}):
            self.assertEqual(prefetch_bytes(), 2097152)
        with mock.patch.dict("os.environ", {"PHASH_PREFETCH_BYTES": "1024"}):
            self.assertEqual(prefetch_bytes(), MIN_PREFETCH_BYTES)
        with mock.patch.dict("os.environ", {"PHASH_PREFETCH_BYTES": "999999999"}):
            self.assertEqual(prefetch_bytes(), MAX_PREFETCH_BYTES)
        with mock.patch.dict("os.environ", {"PHASH_PREFETCH_BYTES": "not-a-number"}):
            self.assertEqual(prefetch_bytes(), PREFETCH_BYTES)
        with mock.patch.dict("os.environ", {}, clear=False):
            import os as _os
            _os.environ.pop("PHASH_PREFETCH_BYTES", None)
            self.assertEqual(prefetch_bytes(), PREFETCH_BYTES)

    def test_gateway_never_exceeds_remaining_budget(self):
        class Response:
            status_code = 206

            def __init__(self, start, end, total):
                self.headers = {"content-range": f"bytes {start}-{end}/{total}"}
                self.data = b"x" * (end - start + 1)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def iter_bytes(self):
                yield self.data

        class Client:
            def stream(self, _method, _url, *, headers, timeout):
                start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
                return Response(start, end, 100_000)

        budget = FingerprintBudget(
            "telegram:-1001234567890:42:999", budget=1024,
        )
        budget.total_size = 100_000
        budget.http_client = Client()
        end, data = budget.fetch(0, 99_999)
        self.assertEqual(end, 1023)
        self.assertEqual(len(data), 1024)
        self.assertEqual(budget.bytes_read, 1024)
        cached_end, cached_data = budget.fetch(0, 1023)
        self.assertEqual((cached_end, len(cached_data), budget.bytes_read), (1023, 1024, 1024))
        with self.assertRaisesRegex(RuntimeError, "budget exhausted"):
            budget.fetch(1024, 2047)

    def test_gateway_prefetches_playback_sized_ranges_and_reuses_them(self):
        class Response:
            status_code = 206

            def __init__(self, start, end, total):
                self.headers = {"content-range": f"bytes {start}-{end}/{total}"}
                self.data = b"x" * (end - start + 1)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def iter_bytes(self):
                yield self.data

        class Client:
            def __init__(self):
                self.ranges = []

            def stream(self, _method, _url, *, headers, timeout):
                start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
                self.ranges.append((start, end))
                return Response(start, end, PREFETCH_BYTES * 2)

        budget = FingerprintBudget(
            "telegram:-1001234567890:42:999", budget=PREFETCH_BYTES * 2,
        )
        budget.total_size = PREFETCH_BYTES * 2
        client = Client()
        budget.http_client = client

        end, first = budget.fetch(0, 65_535)
        self.assertEqual((end, len(first)), (65_535, 65_536))
        end, second = budget.fetch(65_536, 131_071)
        self.assertEqual((end, len(second)), (131_071, 65_536))
        self.assertEqual(client.ranges, [(0, PREFETCH_BYTES - 1)])
        self.assertEqual(budget.bytes_read, PREFETCH_BYTES)

    def test_disk_cache_and_transfer_ledger_survive_a_new_attempt(self):
        class Response:
            status_code = 206

            def __init__(self, start, end, total):
                self.headers = {"content-range": f"bytes {start}-{end}/{total}"}
                self.data = bytes([start // PREFETCH_BYTES % 256]) * (end - start + 1)

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def iter_bytes(self):
                yield self.data

        class Client:
            def __init__(self):
                self.ranges = []

            def stream(self, _method, _url, *, headers, timeout):
                start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
                self.ranges.append((start, end))
                return Response(start, end, PREFETCH_BYTES * 3)

        with tempfile.TemporaryDirectory() as cache_dir:
            first = FingerprintBudget(
                "telegram:-100:1:42", budget=PREFETCH_BYTES * 2,
                cache_dir=cache_dir, cache_id="job-1",
            )
            first.total_size = PREFETCH_BYTES * 3
            first.http_client = Client()
            first.fetch(0, 65_535)
            first.fetch(65_536, 131_071)
            self.assertEqual(first.bytes_read, PREFETCH_BYTES)

            second_client = Client()
            resumed = FingerprintBudget(
                "telegram:-100:1:42", budget=PREFETCH_BYTES * 2,
                cache_dir=cache_dir, cache_id="job-1",
            )
            resumed.total_size = PREFETCH_BYTES * 3
            resumed.http_client = second_client
            _end, data = resumed.fetch(0, 65_535)
            self.assertEqual(len(data), 65_536)
            self.assertEqual(resumed.bytes_read, PREFETCH_BYTES)
            self.assertEqual(second_client.ranges, [])

            resumed.fetch(PREFETCH_BYTES, PREFETCH_BYTES + 65_535)
            self.assertEqual(resumed.bytes_read, PREFETCH_BYTES * 2)
            self.assertEqual(second_client.ranges, [(PREFETCH_BYTES, 2 * PREFETCH_BYTES - 1)])
            with self.assertRaisesRegex(RuntimeError, "budget exhausted"):
                resumed.fetch(2 * PREFETCH_BYTES, 2 * PREFETCH_BYTES + 65_535)

            fresh_job = FingerprintBudget(
                "telegram:-100:1:42", budget=PREFETCH_BYTES,
                cache_dir=cache_dir, cache_id="job-2",
            )
            self.assertEqual(fresh_job.bytes_read, 0)


def frame_bmp(width: int = 160, height: int = 90, colour=(10, 20, 30)) -> bytes:
    handle = BytesIO()
    Image.new("RGB", (width, height), colour).save(handle, format="BMP")
    return handle.getvalue()


def film_image(size: int = 512 * 1024) -> bytes:
    """A front-moov MP4 byte image, enough for the range server to serve a film."""
    ftyp = (16).to_bytes(4, "big") + b"ftyp" + b"isom0000"
    moov = (1016).to_bytes(4, "big") + b"moov" + bytes(1008)
    return (ftyp + moov).ljust(size, b"\x00")


class _Completed:
    """One FFmpeg result, optionally reached through a response that ended early."""

    def __init__(self, *, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"",
                 truncated: bool = False):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.truncated = truncated


class _FakeFfmpeg:
    """``subprocess`` with a scripted answer per launch, recording the window scale."""

    def __init__(self, server, answers):
        self.server = server
        self.answers = list(answers)
        self.scales = []
        self.PIPE = "pipe"
        self.TimeoutExpired = subprocess.TimeoutExpired

    def run(self, argv, **_kwargs):
        self.scales.append(self.server.range_window_scale)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        if answer.truncated:
            self.server.truncated_responses += 1
        return answer


class _FrameServer:
    """The attributes ``_extract_sample_frame`` reads off the range server."""

    def __init__(self):
        self.range_window_scale = 1.0
        self.transfer_error = None
        self.request_ranges = []
        self.truncated_responses = 0


class TestFrameWindowRetry(unittest.TestCase):
    """A response that ended before FFmpeg's frame is read again, wider."""

    def setUp(self):
        self.server = _FrameServer()
        self.budget = types.SimpleNamespace(bytes_read=0, budget=1 << 30)

    def extract(self, *answers):
        fake = _FakeFfmpeg(self.server, list(answers))
        with mock.patch.object(video_fingerprints, "subprocess", fake):
            image = video_fingerprints._extract_sample_frame(
                "ffmpeg", "http://127.0.0.1:1/video.mp4", 12.5, time.monotonic() + 30,
                self.budget, self.server, Image)
        return image, fake

    def test_a_frame_that_ends_at_the_range_end_is_read_again_wider(self):
        truncated = _Completed(stdout=b"", stderr=b"[http] Stream ends prematurely at 4096\n",
                               truncated=True)

        image, fake = self.extract(truncated, _Completed(stdout=frame_bmp()))

        self.assertEqual(image.size, (160, 90))
        self.assertEqual(fake.scales, list(FRAME_WINDOW_SCALES[:2]))
        self.assertEqual(self.server.range_window_scale, FRAME_WINDOW_SCALES[1])

    def test_a_silent_empty_frame_is_retried_too(self):
        """FFmpeg exits 0 with no frame when the range ends exactly on a packet."""
        image, fake = self.extract(_Completed(stdout=b"", stderr=b"", truncated=True),
                                   _Completed(stdout=frame_bmp()))

        self.assertEqual(image.size, (160, 90))
        self.assertEqual(len(fake.scales), 2)

    def test_a_frame_is_not_reread_when_no_response_was_truncated(self):
        """A broken film must not burn five windows per frame."""
        broken = _Completed(stdout=b"", stderr=b"Stream ends prematurely at 4096\n")

        with self.assertRaisesRegex(RuntimeError, "could not extract pHash frame"):
            self.extract(broken)

    def test_the_last_attempt_reads_without_a_window(self):
        truncated = _Completed(stdout=b"", stderr=b"[http] Stream ends prematurely at 4096\n",
                               truncated=True)

        with self.assertRaisesRegex(RuntimeError, "could not extract pHash frame"):
            self.extract(truncated)

        self.assertEqual(self.server.range_window_scale, FRAME_WINDOW_SCALES[-1])
        self.assertIsNone(FRAME_WINDOW_SCALES[-1], "the escape hatch is the uncapped window")

    def test_a_frame_inside_the_window_is_read_once(self):
        image, fake = self.extract(_Completed(stdout=frame_bmp()))

        self.assertEqual(image.size, (160, 90))
        self.assertEqual(fake.scales, [FRAME_WINDOW_SCALES[0]])

    def test_a_real_ffmpeg_error_is_not_retried(self):
        broken = _Completed(returncode=1, stderr=b"Invalid argument", truncated=True)

        with self.assertRaisesRegex(RuntimeError, "Invalid argument"):
            self.extract(broken)

        self.assertEqual(self.server.range_window_scale, FRAME_WINDOW_SCALES[0])

    def test_an_exhausted_budget_is_not_retried(self):
        self.server.transfer_error = "Video fingerprint byte budget exhausted"
        fake = _FakeFfmpeg(self.server, [_Completed(returncode=1, stderr=b"broken pipe")])

        with mock.patch.object(video_fingerprints, "subprocess", fake):
            with self.assertRaisesRegex(RuntimeError, "exhausted its .* transfer budget"):
                video_fingerprints._extract_sample_frame(
                    "ffmpeg", "http://127.0.0.1:1/video.mp4", 1.0, time.monotonic() + 30,
                    self.budget, self.server, Image)

        self.assertEqual(len(fake.scales), 1)


class TestRangeServerWiring(unittest.TestCase):
    """The server FFmpeg talks to knows the film length and the current window."""

    def test_the_server_carries_the_duration_and_a_tight_window(self):
        image = film_image()
        budget = types.SimpleNamespace(total_size=len(image), bytes_read=0, budget=1 << 30,
                                       fetch=lambda start, end: (end, image[start:end + 1]),
                                       load_size=lambda: len(image))

        server, thread = video_fingerprints._start_range_server(budget, 2432)
        try:
            self.assertEqual(server.video_duration, 2432)
            self.assertEqual(server.range_window_scale, 1.0)
            self.assertEqual(server.request_ranges, [])
            self.assertIsNone(server.transfer_error)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_a_server_without_a_duration_still_starts(self):
        image = film_image()
        budget = types.SimpleNamespace(total_size=len(image), bytes_read=0, budget=1 << 30,
                                       fetch=lambda start, end: (end, image[start:end + 1]),
                                       load_size=lambda: len(image))

        server, thread = video_fingerprints._start_range_server(budget)
        try:
            self.assertIsNone(server.video_duration)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertIsNone(server.transfer_error)


class _StallingClient:
    """A range gateway whose first attempts fail in a chosen way."""

    def __init__(self, failures, *, total, mode="timeout", status=503, content_range=None):
        self.failures = failures
        self.total = total
        self.mode = mode
        self.status = status
        self.content_range = content_range
        self.calls = 0

    def stream(self, _method, _url, *, headers, timeout):
        self.calls += 1
        start, end = map(int, headers["Range"].removeprefix("bytes=").split("-"))
        content_range = self.content_range or f"bytes {start}-{end}/{self.total}"
        data = b"y" * (end - start + 1)
        if self.calls <= self.failures:
            if self.mode == "timeout":
                raise httpx.ReadTimeout("timed out")
            if self.mode == "status":
                return _Response(content_range, b"", status=self.status)
            return _Response(content_range, data[:-1])
        return _Response(content_range, data)


class _Response:
    def __init__(self, content_range, data, *, status=206):
        self.status_code = status
        self.headers = {"content-range": content_range}
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def iter_bytes(self):
        yield self.data


class MlHookBudgetTests(unittest.TestCase):
    """A wedged detector must not hold the pHash result."""

    def _state(self):
        state = video_fingerprints._MlExtractionState.__new__(video_fingerprints._MlExtractionState)
        state.dir = ""
        state.frames = [{"index": 0, "timestamp": 1.0, "path": "/tmp/frame_00.jpg"}]
        state.bytes_used = 0
        state.skipped = 0
        state.width = 960
        state.error = None
        return state

    def test_hanging_callback_is_abandoned_with_an_error(self):
        state = self._state()
        release = threading.Event()

        def hang(_frames):
            release.wait(30)

        with mock.patch.dict(os.environ, {"PHASH_FACE_SHADOW_TIMEOUT_SECONDS": "0.1"}):
            started = time.monotonic()
            video_fingerprints._run_ml_hooks(state, hang, None)
            elapsed = time.monotonic() - started
        release.set()

        self.assertLess(elapsed, 10)
        self.assertEqual(state.error, "MlTimeout")

    def test_callback_error_still_only_logs(self):
        state = self._state()

        def boom(_frames):
            raise RuntimeError("detector exploded")

        with mock.patch.dict(os.environ, {"PHASH_FACE_SHADOW_TIMEOUT_SECONDS": "5"}):
            video_fingerprints._run_ml_hooks(state, boom, None)

        self.assertEqual(state.error, "RuntimeError")

    def test_zero_budget_disables_the_cap(self):
        with mock.patch.dict(os.environ, {"PHASH_FACE_SHADOW_TIMEOUT_SECONDS": "0"}):
            self.assertIsNone(video_fingerprints.ml_hook_timeout_seconds())

    def test_default_cap_leaves_room_for_the_callback_deadline(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PHASH_FACE_SHADOW_TIMEOUT_SECONDS", None)
            self.assertEqual(video_fingerprints.ml_hook_timeout_seconds(), 65.0)


if __name__ == "__main__":
    unittest.main()


class TestBlockRetry(unittest.TestCase):
    def _budget(self, client):
        # One block costs one reservation per attempt, so a job that must survive
        # ``block_attempts()`` stalls has to be able to pay for all of them.
        budget = FingerprintBudget("telegram:-1001234567890:42:999", budget=4 * 1024 * 1024)
        budget.total_size = 1024 * 1024
        budget.http_client = client
        return budget

    def test_a_stalled_block_is_retried_instead_of_failing_the_film(self):
        client = _StallingClient(2, total=1024 * 1024)
        budget = self._budget(client)

        with mock.patch("sync.video_fingerprints.time.sleep"):
            start, data = budget.fetch(0, 100)

        self.assertEqual(start, 100)
        self.assertEqual(len(data), 101)
        self.assertEqual(client.calls, 3)

    def test_the_last_error_names_the_block_and_the_attempts(self):
        client = _StallingClient(99, total=1024 * 1024)
        budget = self._budget(client)

        with mock.patch("sync.video_fingerprints.time.sleep"):
            with self.assertRaises(RuntimeError) as caught:
                budget.fetch(0, 100)

        message = str(caught.exception)
        self.assertIn("pHash range block 0-", message)
        self.assertIn(f"failed after {block_attempts()} attempt(s)", message)
        self.assertIn("ReadTimeout", message)
        self.assertEqual(client.calls, block_attempts())

    def test_an_upstream_error_status_is_retried(self):
        client = _StallingClient(1, total=1024 * 1024, mode="status", status=503)
        budget = self._budget(client)

        with mock.patch("sync.video_fingerprints.time.sleep"):
            start, data = budget.fetch(0, 100)

        self.assertEqual(len(data), 101)
        self.assertEqual(client.calls, 2)

    def test_a_short_body_is_retried(self):
        client = _StallingClient(1, total=1024 * 1024, mode="short")
        budget = self._budget(client)

        with mock.patch("sync.video_fingerprints.time.sleep"):
            start, data = budget.fetch(0, 100)

        self.assertEqual(len(data), 101)
        self.assertEqual(client.calls, 2)

    def test_an_ignored_range_is_not_retried(self):
        client = _StallingClient(99, total=1024 * 1024, mode="status", status=200)
        budget = self._budget(client)

        with mock.patch("sync.video_fingerprints.time.sleep"):
            with self.assertRaises(RangeBlockError) as caught:
                budget.fetch(0, 100)

        self.assertIn("answered 200", str(caught.exception))
        self.assertEqual(client.calls, 1)

    def test_a_wrong_range_is_not_retried(self):
        client = _StallingClient(0, total=1024 * 1024,
                                 content_range="bytes 0-100/999999")
        budget = self._budget(client)

        with mock.patch("sync.video_fingerprints.time.sleep"):
            with self.assertRaises(RangeBlockError):
                budget.fetch(0, 100)

        self.assertEqual(client.calls, 1)

    def test_the_timeout_and_attempts_are_tunable_and_clamped(self):
        with mock.patch.dict("os.environ", {"PHASH_BLOCK_TIMEOUT_SECONDS": "45"}):
            self.assertEqual(block_timeout_seconds(), 45.0)
        with mock.patch.dict("os.environ", {"PHASH_BLOCK_TIMEOUT_SECONDS": "1"}):
            self.assertEqual(block_timeout_seconds(), MIN_BLOCK_TIMEOUT_SECONDS)
        with mock.patch.dict("os.environ", {"PHASH_BLOCK_TIMEOUT_SECONDS": "99999"}):
            self.assertEqual(block_timeout_seconds(), MAX_BLOCK_TIMEOUT_SECONDS)
        with mock.patch.dict("os.environ", {"PHASH_BLOCK_TIMEOUT_SECONDS": "nonsense"}):
            self.assertEqual(block_timeout_seconds(), BLOCK_TIMEOUT_SECONDS)
        with mock.patch.dict("os.environ", {"PHASH_BLOCK_ATTEMPTS": "1"}):
            self.assertEqual(block_attempts(), 1)
        with mock.patch.dict("os.environ", {"PHASH_BLOCK_ATTEMPTS": "99"}):
            self.assertEqual(block_attempts(), MAX_BLOCK_ATTEMPTS)
        with mock.patch.dict("os.environ", {"PHASH_BLOCK_ATTEMPTS": "0"}):
            self.assertEqual(block_attempts(), 1)
