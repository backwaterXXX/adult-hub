"""P1 regression: one byte/time geometry in the playback capabilities answer (road31 T2).

``GET /api/v1/playback/capabilities`` used to advertise a fixed ``seek_alignment_bytes`` (1048576)
while the same body published ``reserve_budget.block_bytes`` straight from the live transport config
(524288 by default, and whatever ``TELEGRAM_DOWNLOAD_BLOCK_BYTES`` the operator set).  A client
therefore could not line a range request up with the block the resolver actually moves, nor turn
``target_buffer_seconds`` into a byte window.

These tests pin the fixed contract, all through the released route (no DB, no service, no network):

  (a) the announced number equals the transport block and the reserve unit -- one number, not a
      literal that drifted from the shipped default;
  (b) it follows the transport configuration, both from a live manager and from the environment
      alone before any stream exists;
  (c) the governor fallback keeps every other key and gains only the new units, with the
      ``Cache-Control: private, no-store`` header untouched;
  (d) the query-parameter variant is still rejected with a 400 before the geometry is consulted.
"""
from __future__ import annotations

import os
import unittest
from unittest.mock import MagicMock, patch

from starlette.testclient import TestClient

from resolver.desktop_api import create_desktop_integration_app
from resolver.telegram_stream import ParallelTelegramStreamManager

DEFAULT_BLOCK = 524288
AUTH = {"Authorization": "Bearer ah_tok_test_dummy"}
CONFIG_TARGET = "resolver.providers.telegram_download._get_stream_manager_config"
MANAGER_TARGET = "resolver.providers.telegram_download._global_stream_manager"
GOVERNOR_TARGET = "common.adaptive_throttle.get_default_governor"


class _Governor:
    """The governor shape ``ParallelTelegramStreamManager`` and the capabilities fallback read."""

    def __init__(self, mem_util: float = 0.25) -> None:
        self.mem_util = mem_util

    def snapshot(self) -> dict:
        return {
            "enabled": True, "level": 0,
            "memory_utilization": self.mem_util, "cpu_utilization": 0.30,
        }

    def background_limit(self, base: int) -> int:
        return base


def _manager(block_size: int, cache_ttl_seconds: float) -> ParallelTelegramStreamManager:
    return ParallelTelegramStreamManager(
        workers=4, global_workers=6, block_size=block_size,
        read_ahead_bytes=8 * 1024 * 1024, max_cache_bytes=32 * 1024 * 1024,
        cache_ttl_seconds=cache_ttl_seconds, resource_governor=_Governor(),
    )


class AdviceGeometryRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        for target in (
            patch("resolver.desktop_api._db_connection", return_value=MagicMock()),
            patch("resolver.desktop_api._verify_client_session", return_value=None),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.client = TestClient(create_desktop_integration_app())

    def _ask(self, path: str = "/api/v1/playback/capabilities"):
        return self.client.get(path, headers=AUTH)

    # (a) one number across seek alignment, the injected unit and the real reserve budget.
    def test_default_answer_agrees_with_the_reserve_budget_block(self) -> None:
        mgr = _manager(DEFAULT_BLOCK, 120.0)
        with patch(MANAGER_TARGET, mgr):
            body = self._ask().json()
        advice = body["adaptive_buffering"]
        self.assertEqual(body["seek_alignment_bytes"], DEFAULT_BLOCK)
        self.assertEqual(advice["block_bytes"], DEFAULT_BLOCK)
        self.assertEqual(advice["reserve_budget"]["block_bytes"], mgr.block_size)
        self.assertEqual(body["seek_alignment_bytes"], advice["reserve_budget"]["block_bytes"])
        self.assertEqual(advice["cache_idle_ttl_seconds"], 120.0)

    # (b1) a live manager that was built with a different block unit is obeyed, not overridden.
    def test_seek_alignment_follows_the_live_manager_block(self) -> None:
        mgr = _manager(262144, 300.0)
        with patch(MANAGER_TARGET, mgr):
            body = self._ask().json()
        advice = body["adaptive_buffering"]
        self.assertEqual(body["seek_alignment_bytes"], 262144)
        self.assertEqual(advice["block_bytes"], 262144)
        self.assertEqual(advice["reserve_budget"]["block_bytes"], 262144)
        self.assertEqual(advice["cache_idle_ttl_seconds"], 300.0)

    # (b2) before any stream exists there is no manager: the same env the manager is built from
    # must drive the answer, so a poll and the next poll never disagree on the geometry.
    def test_seek_alignment_follows_operator_configuration_without_a_manager(self) -> None:
        env = {"TELEGRAM_DOWNLOAD_BLOCK_BYTES": "262144", "TELEGRAM_STREAM_CACHE_TTL_SECONDS": "300"}
        with patch.dict(os.environ, env), patch(MANAGER_TARGET, None), \
                patch(GOVERNOR_TARGET, return_value=_Governor()):
            body = self._ask().json()
        advice = body["adaptive_buffering"]
        self.assertEqual(body["seek_alignment_bytes"], 262144)
        self.assertEqual(advice["block_bytes"], 262144)
        self.assertEqual(advice["cache_idle_ttl_seconds"], 300.0)

    # (a-default) the shipped default, read straight through the unpatched config, is the block the
    # answer advertises -- it is no longer the 1048576 literal that drifted from TELEGRAM config.
    def test_unconfigured_default_is_the_transport_block(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch(MANAGER_TARGET, None), \
                patch(GOVERNOR_TARGET, return_value=_Governor()):
            body = self._ask().json()
            from resolver.providers.telegram_download import _get_stream_manager_config
            configured = _get_stream_manager_config()["block_size"]
        advice = body["adaptive_buffering"]
        self.assertEqual(configured, DEFAULT_BLOCK)
        self.assertEqual(body["seek_alignment_bytes"], configured)
        self.assertEqual(advice["block_bytes"], configured)
        self.assertNotEqual(body["seek_alignment_bytes"], 1048576)

    # (c) the governor fallback keeps every other key and gains only the two units, header intact.
    def test_governor_fallback_keeps_other_keys_and_adds_only_the_units(self) -> None:
        with patch(MANAGER_TARGET, None), patch(GOVERNOR_TARGET, return_value=_Governor(0.25)):
            resp = self._ask()
        body = resp.json()
        advice = body["adaptive_buffering"]
        self.assertEqual(resp.headers.get("cache-control"), "private, no-store")
        self.assertEqual(advice["recommended_profile"], "standard")
        self.assertEqual(advice["target_buffer_seconds"], 20.0)
        self.assertEqual(advice["parallel_downloads"], 3)
        self.assertEqual(advice["reason"], "default")
        self.assertEqual(advice["advice_scope"], "global")  # unbound binding fields survive
        # geometry is published even though the governor advice has no reserve_budget at all.
        self.assertNotIn("reserve_budget", advice)
        self.assertIn("block_bytes", advice)
        self.assertIn("cache_idle_ttl_seconds", advice)
        self.assertTrue(advice["cache_idle_ttl_seconds"] > 0)
        # the one-number rule holds regardless of what the surrounding config happens to be.
        self.assertEqual(body["seek_alignment_bytes"], advice["block_bytes"])

    # (d) the strict query-parameter contract is untouched: 400, no-store, manager never consulted.
    def test_query_parameter_variant_is_still_rejected(self) -> None:
        seen: list[dict] = []

        class _Probe:
            block_size = DEFAULT_BLOCK
            cache_ttl_seconds = 120.0

            def get_adaptive_advice(self, **kwargs):
                seen.append(kwargs)
                return {}

        with patch(MANAGER_TARGET, _Probe()):
            resp = self._ask("/api/v1/playback/capabilities?foo=bar")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.headers.get("cache-control"), "private, no-store")
        self.assertEqual(seen, [], "a rejected ask must not consult the manager or the geometry")

    # guard: a manager that hands back advice without a reserve_budget still receives the units.
    def test_injection_does_not_depend_on_reserve_budget(self) -> None:
        class _NoBudget:
            block_size = 131072
            cache_ttl_seconds = 90.0

            def get_adaptive_advice(self, **kwargs):
                return {"recommended_profile": "standard", "reason": "default"}

        with patch(MANAGER_TARGET, _NoBudget()):
            body = self._ask().json()
        advice = body["adaptive_buffering"]
        self.assertEqual(body["seek_alignment_bytes"], 131072)
        self.assertEqual(advice["block_bytes"], 131072)
        self.assertEqual(advice["cache_idle_ttl_seconds"], 90.0)
        self.assertNotIn("reserve_budget", advice)

    # guard: if the advice call explodes the endpoint must still publish a coherent geometry.
    def test_advice_failure_still_leaves_one_consistent_number(self) -> None:
        class _Boom:
            block_size = 65536
            cache_ttl_seconds = 45.0

            def get_adaptive_advice(self, **kwargs):
                raise RuntimeError("planner blew up")

        with patch(MANAGER_TARGET, _Boom()):
            resp = self._ask()
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["seek_alignment_bytes"], 65536)
        # adaptive_buffering was never built, so the geometry only lives on seek_alignment_bytes,
        # but it must stay internally consistent rather than fall back to a stale literal.
        self.assertNotIn("adaptive_buffering", body)


if __name__ == "__main__":
    unittest.main()
