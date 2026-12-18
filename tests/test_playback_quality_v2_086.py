"""0.8.6 contract tests: partial playback quality reports (metrics_version=2).

The suite is database-free: it validates the payload contract, the storage call and
the discovery hints a client needs before it may send v2 at all.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from starlette.requests import Request

import resolver.desktop_api as desktop_api
from resolver.desktop_api import BoundedValidationError, _validate_playback_quality_payload


def _request(path: str, method: str = "GET", *, headers=None) -> Request:
    return Request({
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()],
    })


class PlaybackQualityVersionTests(unittest.TestCase):
    V1_PAYLOAD = {
        "session_id": "0123456789abcdef-0123456789abcdef",
        "started": True,
        "first_frame_ms": 420,
        "rebuffer_count": 2,
        "rebuffer_duration_ms": 900,
        "seek_resume_count": 1,
        "seek_resume_avg_ms": 310,
        "seek_instant_count": 4,
        "dropped_frames": 0,
        "retry_count": 1,
    }

    def test_v1_payload_semantics_are_unchanged(self):
        session_id, metrics = _validate_playback_quality_payload(dict(self.V1_PAYLOAD))
        self.assertEqual(session_id, self.V1_PAYLOAD["session_id"])
        self.assertEqual(metrics, {key: value for key, value in self.V1_PAYLOAD.items()
                                   if key != "session_id"})

    def test_explicit_v1_is_still_accepted(self):
        payload = {**self.V1_PAYLOAD, "metrics_version": 1}
        _session_id, metrics = _validate_playback_quality_payload(payload)
        self.assertEqual(metrics["rebuffer_count"], 2)

    def test_v1_still_defaults_absent_counters_to_zero(self):
        payload = {"session_id": self.V1_PAYLOAD["session_id"]}
        _session_id, metrics = _validate_playback_quality_payload(payload)
        self.assertEqual(metrics["rebuffer_count"], 0)
        self.assertIsNone(metrics["first_frame_ms"])
        self.assertIsNone(metrics["seek_resume_avg_ms"])
        self.assertIs(metrics["started"], False)

    def _v2(self, **overrides):
        payload = {
            "session_id": self.V1_PAYLOAD["session_id"],
            "started": True,
            "metrics_version": 2,
            "rebuffer_count": 2,
            "rebuffer_duration_ms": 900,
            "seek_resume_count": 1,
            "seek_instant_count": 4,
            "dropped_frames": 0,
            "retry_count": 1,
        }
        payload.update(overrides)
        return payload

    def test_v2_relaxes_only_the_two_latencies(self):
        _session_id, metrics = _validate_playback_quality_payload(self._v2())
        self.assertIsNone(metrics["first_frame_ms"])
        self.assertIsNone(metrics["seek_resume_avg_ms"])
        self.assertEqual(metrics["rebuffer_count"], 2)
        self.assertEqual(metrics["seek_instant_count"], 4)

    def test_v2_stores_a_measured_zero_distinctly_from_an_absent_latency(self):
        _session_id, metrics = _validate_playback_quality_payload(
            self._v2(first_frame_ms=0, seek_resume_avg_ms=None),
        )
        self.assertEqual(metrics["first_frame_ms"], 0)
        self.assertIsNone(metrics["seek_resume_avg_ms"])
        self.assertEqual(metrics["dropped_frames"], 0)

    def test_v2_refuses_every_unmeasured_counter_by_name(self):
        """A counter cannot be stored as "not measured" yet, so it must be sent."""
        counters = ("rebuffer_count", "rebuffer_duration_ms", "seek_resume_count",
                    "seek_instant_count", "dropped_frames", "retry_count")
        for name in counters:
            for payload in (self._v2(**{name: None}), self._v2_missing(name)):
                with self.subTest(counter=name, payload=payload):
                    with self.assertRaises(BoundedValidationError) as ctx:
                        _validate_playback_quality_payload(payload)
                    self.assertIn(name, str(ctx.exception))
                    self.assertIn("metrics_version 2", str(ctx.exception))

    def _v2_missing(self, name):
        payload = self._v2()
        payload.pop(name)
        return payload

    def test_v2_still_requires_the_session_identifier(self):
        with self.assertRaises(BoundedValidationError):
            _validate_playback_quality_payload({"metrics_version": 2, "started": True})
        with self.assertRaises(BoundedValidationError):
            _validate_playback_quality_payload(self._v2(session_id="short"))
        with self.assertRaises(BoundedValidationError):
            _validate_playback_quality_payload(self._v2(started="yes"))

    def test_unknown_metrics_version_is_rejected(self):
        for version in (0, 3, "2", 2.0, True):
            with self.subTest(version=version):
                with self.assertRaises(BoundedValidationError):
                    _validate_playback_quality_payload(self._v2(metrics_version=version))

    def test_v2_rejects_out_of_range_values(self):
        for payload in (
            self._v2(dropped_frames=-1),
            self._v2(retry_count=1_001),
            self._v2(first_frame_ms=3_600_001),
            self._v2(seek_resume_count=True),
            self._v2(rebuffer_duration_ms=43_200_001),
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(BoundedValidationError):
                    _validate_playback_quality_payload(payload)


class PlaybackQualityRouteTests(unittest.TestCase):
    def test_route_stores_the_v2_report_without_inventing_latencies(self):
        endpoint = desktop_api.post_playback_quality
        records = []

        class _AdminConnection:
            def commit(self):
                return None

            def close(self):
                return None

        async def run():
            request = _request("/api/v1/usage/playback-quality", "POST",
                               headers={"authorization": "Bearer client-access-token"})
            with patch.object(desktop_api, "_parse_json_object",
                              new=AsyncMock(return_value=(
                                  {"session_id": "0123456789abcdef-0123456789abcdef",
                                   "started": True, "metrics_version": 2,
                                   "rebuffer_count": 5, "rebuffer_duration_ms": 0,
                                   "seek_resume_count": 0, "seek_instant_count": 0,
                                   "dropped_frames": 0, "retry_count": 0}, None))), \
                    patch.object(desktop_api, "_db_connection",
                                 new=Mock(return_value=_AdminConnection())), \
                    patch.object(desktop_api, "_verify_client_session",
                                 new=Mock(return_value={"device_id": "tv-1", "session_id": "s"})), \
                    patch.object(desktop_api, "record_playback_quality_event",
                                 new=Mock(side_effect=lambda *a, **kw: records.append(kw))):
                return await endpoint(request)

        response = asyncio.run(run())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(records[0]["session_id"], "0123456789abcdef-0123456789abcdef")
        self.assertEqual(records[0]["rebuffer_count"], 5)
        self.assertIsNone(records[0]["first_frame_ms"])
        self.assertIsNone(records[0]["seek_resume_avg_ms"])


class DiscoveryHintTests(unittest.TestCase):
    def test_version_endpoint_advertises_the_v2_quality_and_phash_support(self):
        from resolver.desktop_api import get_version_discovery

        async def run():
            with patch.dict(os.environ, {"PHASH_UPLOAD_ENABLED": "true"}):
                return await get_version_discovery()

        response = asyncio.run(run())
        import json

        payload = json.loads(response.body)
        self.assertEqual(payload["capabilities"]["playback_quality_metrics_version"], 2)
        self.assertIs(payload["capabilities"]["video_phash"], True)
        self.assertEqual(payload["endpoints"]["video_phash"], "/api/v1/video-phash")

    def test_version_endpoint_does_not_promise_phash_when_it_is_disabled(self):
        from resolver.desktop_api import get_version_discovery

        async def run():
            with patch.dict(os.environ, {"PHASH_UPLOAD_ENABLED": "false"}):
                return await get_version_discovery()

        response = asyncio.run(run())
        import json

        self.assertIs(json.loads(response.body)["capabilities"]["video_phash"], False)


if __name__ == "__main__":
    unittest.main()
