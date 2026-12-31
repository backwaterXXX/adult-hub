"""Stage 4 unit and integration tests for adaptive buffering, seek cancellation, and session diagnostics."""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import patch

from resolver.desktop_api import (
    BoundedValidationError,
    _validate_playback_quality_payload,
    get_playback_capabilities,
)
from resolver.playback_session_diagnostics import (
    classify_session_root_cause,
    compute_stalls_per_hour,
)
from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.transfer_metrics import get_transfer_metrics


class _MockGovernor:
    def __init__(self, mem_util: float | None = 0.40, cpu_util: float | None = 0.30, level: int = 0) -> None:
        self.mem_util = mem_util
        self.cpu_util = cpu_util
        self.level = level

    def snapshot(self) -> dict:
        return {
            "enabled": True,
            "level": self.level,
            "memory_utilization": self.mem_util,
            "cpu_utilization": self.cpu_util,
        }

    def background_limit(self, base: int) -> int:
        return base


class TestStage4AdaptiveBuffering(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        get_transfer_metrics().reset()

    def test_buffer_plan_scales_to_bitrate_stability_and_memory(self) -> None:
        gov = _MockGovernor(mem_util=0.35)
        mgr = ParallelTelegramStreamManager(
            workers=4,
            global_workers=6,
            block_size=524288,
            read_ahead_bytes=32 * 1024 * 1024,
            max_cache_bytes=64 * 1024 * 1024,
            resource_governor=gov,
        )

        # 1. Fast stable link on modest bitrate -> compact buffer (12s) & 1 worker to cut seek waste.
        mgr._key_throughput_bps["fast_key"] = 40_000_000.0  # 40 Mbps
        fast_plan = mgr.compute_stream_buffer_plan(key="fast_key", bitrate_bps=4_000_000)
        self.assertEqual(fast_plan.reason, "fast_stable_link")
        self.assertEqual(fast_plan.buffer_seconds, 12.0)
        self.assertEqual(fast_plan.stream_workers, 1)

        # 2. Low headroom or unstable link -> deep buffer (36-40s) & full parallel workers.
        mgr._key_throughput_bps["slow_key"] = 5_000_000.0  # 5 Mbps vs 4 Mbps video (1.25x headroom)
        slow_plan = mgr.compute_stream_buffer_plan(key="slow_key", bitrate_bps=4_000_000)
        self.assertEqual(slow_plan.reason, "low_headroom")
        self.assertEqual(slow_plan.buffer_seconds, 36.0)
        self.assertEqual(slow_plan.stream_workers, 4)

        mgr._key_instability["flaky_key"] = 2.0
        flaky_plan = mgr.compute_stream_buffer_plan(key="flaky_key", bitrate_bps=8_000_000)
        self.assertEqual(flaky_plan.reason, "unstable_link")
        self.assertEqual(flaky_plan.buffer_seconds, 40.0)
        self.assertGreater(flaky_plan.read_ahead_blocks, fast_plan.read_ahead_blocks)

        # 3. High memory pressure -> shrinks buffer & workers cleanly.
        gov.mem_util = 0.90
        pressured_plan = mgr.compute_stream_buffer_plan(key="flaky_key", bitrate_bps=8_000_000)
        self.assertEqual(pressured_plan.reason, "memory_pressure")
        self.assertLessEqual(pressured_plan.read_ahead_blocks, 4)
        self.assertLessEqual(pressured_plan.stream_workers, 2)

    async def test_seek_cancels_superseded_prefetches_immediately(self) -> None:
        mgr = ParallelTelegramStreamManager(
            workers=3,
            global_workers=6,
            block_size=1024,
            read_ahead_bytes=8192,
            max_cache_bytes=65536,
            resource_governor=_MockGovernor(mem_util=0.25),
        )
        total = 32 * 1024
        prefetch_started = asyncio.Event()
        superseded_cancelled = 0

        async def slow_fetch(offset: int, length: int) -> bytes:
            nonlocal superseded_cancelled
            blk = offset // 1024
            if blk == 0 or blk >= 20:
                return bytes([blk % 256]) * length
            # Older prefetch blocks 1..8 stall on purpose until seek cancels them.
            prefetch_started.set()
            try:
                await asyncio.sleep(5.0)
                return b"x" * length
            except asyncio.CancelledError:
                superseded_cancelled += 1
                raise

        try:
            gen1 = mgr.stream(
                key="tg:-1001:1:doc",
                offset=0,
                length=16 * 1024,
                total=total,
                fetch=slow_fetch,
                bitrate_bps=4_000_000,
                playback_session_id="sess_seek_cancel_01",
            )
            # First chunk returns immediately while prefetches 1..8 are scheduled.
            first = await gen1.__anext__()
            self.assertEqual(len(first), 1024)
            await asyncio.wait_for(prefetch_started.wait(), timeout=1.0)

            # Now simulate an immediate seek to block 20 on the same session BEFORE gen1 exits.
            gen2 = mgr.stream(
                key="tg:-1001:1:doc",
                offset=20 * 1024,
                length=1024,
                total=total,
                fetch=slow_fetch,
                bitrate_bps=4_000_000,
                playback_session_id="sess_seek_cancel_01",
            )
            seek_chunk = await asyncio.wait_for(gen2.__anext__(), timeout=1.0)
            self.assertEqual(len(seek_chunk), 1024)
            self.assertGreaterEqual(mgr._cancelled_post_seek_jobs, 1)
            await asyncio.sleep(0.05)
            self.assertGreaterEqual(superseded_cancelled, 1)

            await gen2.aclose()
            await gen1.aclose()
        finally:
            await mgr.close()


class TestStage4DiagnosticsAndCapabilities(unittest.TestCase):
    def test_root_cause_classifier_separates_causes_and_respects_unknown(self) -> None:
        base_ok = {
            "started": True,
            "first_frame_ms": 380,
            "rebuffer_count": 0,
            "rebuffer_duration_ms": 0,
            "retry_count": 0,
            "dropped_frames": 0,
        }
        cause, _ = classify_session_root_cause(base_ok, [{"status": 206, "start_ms": 180, "bytes_sent": 100000}])
        self.assertEqual(cause, "healthy")

        dec_cause, _ = classify_session_root_cause({**base_ok, "started": False, "error_category": "decoder"}, [])
        self.assertEqual(dec_cause, "decoding_issue")

        srv_cause, _ = classify_session_root_cause(
            {**base_ok, "rebuffer_count": 3},
            [{"status": 206, "start_ms": 1800, "bytes_sent": 50000}],
            {"level": 2, "cpu_utilization": 0.92, "memory_utilization": 0.70},
        )
        self.assertEqual(srv_cause, "server_overload")

        src_cause, _ = classify_session_root_cause(
            {**base_ok, "rebuffer_count": 2},
            [{"status": 504, "start_ms": 4200, "bytes_sent": 0}],
            {"level": 0, "cpu_utilization": 0.25, "memory_utilization": 0.30},
        )
        self.assertEqual(src_cause, "source_delay")

        net_cause, _ = classify_session_root_cause(
            {**base_ok, "rebuffer_count": 4, "retry_count": 1},
            [{"status": 206, "start_ms": 120, "bytes_sent": 524288}],
            {"level": 0, "cpu_utilization": 0.20, "memory_utilization": 0.30},
        )
        self.assertEqual(net_cause, "network_issue")

        # Missing evidence on failure/stalls MUST return unknown, never a fabricated cause.
        unk_cause, _ = classify_session_root_cause({**base_ok, "started": False, "first_frame_ms": None}, [])
        self.assertEqual(unk_cause, "unknown")
        unk_stalls, _ = classify_session_root_cause({**base_ok, "rebuffer_count": 2}, [])
        self.assertEqual(unk_stalls, "unknown")

    def test_stalls_per_hour_and_additive_v2_payload_validation(self) -> None:
        self.assertIsNone(compute_stalls_per_hour(3, None))
        self.assertIsNone(compute_stalls_per_hour(3, 500))
        self.assertEqual(compute_stalls_per_hour(2, 1_800_000), 4.0)

        sid, metrics = _validate_playback_quality_payload({
            "session_id": "0123456789abcdef-0123456789abcdef",
            "started": True,
            "metrics_version": 2,
            "first_frame_ms": 410,
            "rebuffer_count": 1,
            "rebuffer_duration_ms": 900,
            "seek_resume_count": 1,
            "seek_resume_avg_ms": 240,
            "seek_instant_count": 2,
            "dropped_frames": 3,
            "retry_count": 0,
            "video_id": "telegram:-1001:42:doc42",
            "client_platform": "android_tv",
            "playback_duration_ms": 900_000,
            "post_cancel_bytes": 65536,
            "error_category": "none",
            "buffer_profile": "standard",
            "bitrate_bps": 4_500_000,
        })
        self.assertTrue(sid.startswith("01234567"))
        self.assertEqual(metrics["client_platform"], "android_tv")
        self.assertEqual(metrics["playback_duration_ms"], 900_000)

        with self.assertRaises(BoundedValidationError):
            _validate_playback_quality_payload({
                "session_id": "0123456789abcdef-0123456789abcdef",
                "started": True,
                "metrics_version": 2,
                "rebuffer_count": 0,
                "rebuffer_duration_ms": 0,
                "seek_resume_count": 0,
                "seek_instant_count": 0,
                "dropped_frames": 0,
                "retry_count": 0,
                "error_category": "bogus_category",
            })

    def test_playback_capabilities_exposes_adaptive_buffering_advice(self) -> None:
        from starlette.datastructures import Headers
        from starlette.requests import Request
        from resolver import desktop_api

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/playback/capabilities",
            "query_string": b"",
            "headers": Headers({"authorization": "Bearer valid-token"}).raw,
            "client": ("127.0.0.1", 50000),
        }
        req = Request(scope)

        class _Conn:
            def close(self):
                return None

        async def run():
            with patch.object(desktop_api, "_db_connection", return_value=_Conn()), \
                 patch.object(desktop_api, "_verify_client_session", return_value={"session_id": "s1"}):
                return await get_playback_capabilities(req)

        resp = asyncio.run(run())
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.body)
        self.assertIn("adaptive_buffering", body)
        self.assertIn("target_buffer_seconds", body["adaptive_buffering"])
        # road31 T2: ``seek_alignment_bytes`` is derived from the transport block, no longer the
        # fixed 1048576 that drifted from TELEGRAM_DOWNLOAD_BLOCK_BYTES, and the same unit rides in
        # ``adaptive_buffering`` so the two figures cannot disagree (the answer here is the governor
        # fallback -- no live manager -- so the unit still has to be published).
        self.assertNotEqual(body["seek_alignment_bytes"], 1048576)
        self.assertEqual(body["seek_alignment_bytes"], body["adaptive_buffering"]["block_bytes"])
        self.assertIn("cache_idle_ttl_seconds", body["adaptive_buffering"])


if __name__ == "__main__":
    unittest.main()
