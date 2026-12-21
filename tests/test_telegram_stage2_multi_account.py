"""Stage 2 unit and integration tests for multi-account Telegram routing, telemetry, and failover."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from common.transfer_priority import transfer_role
from resolver import admin_v2_telegram_auth
from resolver.providers import telegram as tg
from resolver.providers.telegram_account_store import (
    _MEMORY_ACCOUNTS,
    _MEMORY_CHANNEL_ACCESS,
    list_channel_access,
    set_channel_access,
    set_memory_only_mode,
    upsert_account,
)
from resolver.providers.telegram_filesize import clear_file_size_cache
from resolver.providers.telegram_message_cache import _ENTITY_CACHE, _MESSAGE_CACHE
from resolver.providers.telegram_router import (
    TelegramAccountRouter,
    get_telegram_router,
    reset_telegram_router,
)


async def _allow_all(account_ids):
    return list(account_ids)


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ChannelPrivateError(Exception):
    pass


_ChannelPrivateError.__name__ = "ChannelPrivateError"


class _FloodWaitError(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


_FloodWaitError.__name__ = "FloodWaitError"


class _MockAdmin:
    def _admin_blocked(self, _request) -> bool:
        return False

    def _is_loopback(self, _request) -> bool:
        return True

    def _authorized(self, _request) -> bool:
        return True


class _MockManager:
    async def get_status(self, account_id: str, check_live: bool = False) -> dict:
        return {
            "account_id": account_id,
            "status": "authorized",
            "authorized": True,
            "has_session_file": True,
            "api_configured": True,
            "phone_mask": "+48***123",
        }


class _DocumentAttributeVideo:
    def __init__(self, duration: int = 600, w: int = 1280, h: int = 720, file_name: str = "clip.mp4") -> None:
        self.duration = duration
        self.w = w
        self.h = h
        self.file_name = file_name


def _make_doc(doc_id: str = "doc_1", size: int = 1_048_576, duration: int = 600):
    return SimpleNamespace(
        id=doc_id,
        size=size,
        mime_type="video/mp4",
        attributes=[_DocumentAttributeVideo(duration=duration, file_name="clip.mp4", w=1280, h=720)],
        thumbs=[SimpleNamespace(type="s", size=2048)],
    )


def _make_message(msg_id: int = 42, doc_id: str = "doc_1"):
    doc = _make_doc(doc_id=doc_id)
    media = SimpleNamespace(document=doc, alt_documents=[])
    return SimpleNamespace(
        id=msg_id,
        message="Test Stage 2 Clip",
        media=media,
        document=doc,
        photo=None,
        date=None,
    )


class TestStage2TelemetryAndScheduling(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        _MEMORY_ACCOUNTS.clear()
        _MEMORY_CHANNEL_ACCESS.clear()
        set_memory_only_mode(True)
        self.clock = _FakeClock()
        self.tmp = Path(tempfile.mkdtemp(prefix="tg-stage2-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.router = TelegramAccountRouter(clock=self.clock, max_leases_per_account=4)
        self.router._client_factory = lambda *args: MagicMock(is_connected=lambda: True)
        auth_patch = patch("resolver.providers.telegram_router.authorized_account_ids", _allow_all)
        auth_patch.start()
        self.addCleanup(auth_patch.stop)

        for aid in ("acc_a", "acc_b"):
            p = self.tmp / f"{aid}.session"
            p.write_bytes(b"session-bytes")
            upsert_account(aid, label=aid, session_file=str(p), enabled=True)
            set_channel_access(aid, "-100555", "accessible")

    def tearDown(self) -> None:
        set_memory_only_mode(False)

    async def test_telemetry_flood_wait_roles_and_operation_latency(self) -> None:
        """Per-account metrics track cumulative/last FloodWait, role active ops, and op latency."""
        self.router.record_flood_wait("acc_a", 12)
        self.clock.advance(20.0)
        self.router.record_flood_wait("acc_a", 30)

        m = self.router.get_account_metrics("acc_a")
        self.assertEqual(m["flood_wait_count"], 2)
        self.assertEqual(m["flood_wait_seconds_total"], 42)
        self.assertEqual(m["last_flood_wait_seconds"], 30)
        self.assertGreater(m["cooldown_seconds"], 0)

        self.clock.advance(35.0)
        m_after = self.router.get_account_metrics("acc_a")
        self.assertEqual(m_after["cooldown_seconds"], 0)
        self.assertEqual(m_after["flood_wait_seconds_total"], 42)
        self.assertEqual(m_after["last_flood_wait_seconds"], 30)

        async with self.router.channel_lease("-100555", affinity_account="acc_a", role="playback"):
            async with self.router.channel_lease("-100555", affinity_account="acc_a", role="background"):
                mid = self.router.get_account_metrics("acc_a")
                self.assertEqual(mid["active_ops"], 2)
                self.assertEqual(mid["active_playback_ops"], 1)
                self.assertEqual(mid["active_background_ops"], 1)

        done = self.router.get_account_metrics("acc_a")
        self.assertEqual(done["active_ops"], 0)
        self.assertEqual(done["active_playback_ops"], 0)
        self.assertEqual(done["active_background_ops"], 0)

        self.router.record_operation_latency("acc_a", 45.0)
        self.router.record_operation_latency("acc_a", 75.0)
        self.assertEqual(self.router.get_account_metrics("acc_a")["operation_latency_ms"], 60.0)

    async def test_background_avoids_playback_active_account(self) -> None:
        """Background work avoids an account with an active playback stream at equal total load."""
        async with self.router.channel_lease("-100555", affinity_account="acc_a", role="playback"):
            async with self.router.channel_lease("-100555", affinity_account="acc_b", role="background"):
                # Both acc_a and acc_b have 1 total lease; background must pick acc_b (0 playback ops).
                chosen_bg = await self.router.select_eligible_account("-100555", role="background")
                self.assertEqual(chosen_bg, "acc_b")
                # Also verify ContextVar transfer_role('background') propagates automatically.
                with transfer_role("background"):
                    self.assertEqual(await self.router.select_eligible_account("-100555"), "acc_b")
                # Even with a second background lease on acc_b, third background still avoids acc_a's playback.
                async with self.router.channel_lease("-100555", affinity_account="acc_b", role="background"):
                    chosen_bg2 = await self.router.select_eligible_account("-100555", role="background")
                    self.assertEqual(chosen_bg2, "acc_b")

    async def test_equal_load_prefers_lower_latency_and_higher_throughput(self) -> None:
        """Within the same access tier and equal active leases, faster/lower-latency peer wins."""
        # Case 1: Same latency tier (<100 ms), acc_b has higher throughput -> picks acc_b.
        self.router.record_buffer_init_latency("acc_a", 60.0)
        self.router.record_bytes("acc_a", 1 * 1024 * 1024)
        self.router.record_buffer_init_latency("acc_b", 70.0)
        self.router.record_bytes("acc_b", 8 * 1024 * 1024)
        self.assertEqual(await self.router.select_eligible_account("-100555", role="playback"), "acc_b")

        # Case 2: acc_b degrades into a higher latency tier (350 ms) vs acc_a (60 ms) -> picks acc_a.
        for _ in range(20):
            self.router.record_buffer_init_latency("acc_b", 350.0)
        self.assertEqual(await self.router.select_eligible_account("-100555", role="playback"), "acc_a")

    async def test_api_v2_accounts_exposes_stage2_metrics(self) -> None:
        """/api/v2/telegram/accounts returns active role breakdown, op latency, and flood total."""
        app = FastAPI()
        app.include_router(admin_v2_telegram_auth.build_router(_MockAdmin()))
        client = TestClient(app)

        await reset_telegram_router()
        live_router = get_telegram_router()
        live_router.record_flood_wait("acc_a", 25)
        live_router.record_operation_latency("acc_b", 48.5)
        live_router._active_leases["acc_b"] = 1
        live_router._active_background_leases["acc_b"] = 1

        with patch("resolver.admin_v2_telegram_auth.get_telegram_login_manager", return_value=_MockManager()):
            resp = client.get("/api/v2/telegram/accounts")
        await reset_telegram_router()

        self.assertEqual(resp.status_code, 200)
        accounts = {row["account_id"]: row for row in resp.json()["accounts"]}
        self.assertEqual(accounts["acc_a"]["metrics"]["flood_wait_seconds_total"], 25)
        self.assertEqual(accounts["acc_a"]["metrics"]["last_flood_wait_seconds"], 25)
        self.assertEqual(accounts["acc_b"]["metrics"]["active_background_ops"], 1)
        self.assertEqual(accounts["acc_b"]["metrics"]["active_playback_ops"], 0)
        self.assertEqual(accounts["acc_b"]["metrics"]["operation_latency_ms"], 48.5)


class TestStage2FailoverAndFloodGuard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await reset_telegram_router()
        _MEMORY_ACCOUNTS.clear()
        _MEMORY_CHANNEL_ACCESS.clear()
        _MESSAGE_CACHE.clear()
        _ENTITY_CACHE.clear()
        clear_file_size_cache()
        tg._CLIENT_LEASE_SEAM = None
        set_memory_only_mode(True)

        self.tmp = Path(tempfile.mkdtemp(prefix="tg-failover-"))
        for aid in ("acc_a", "acc_b"):
            p = self.tmp / f"{aid}.session"
            p.write_bytes(b"session")
            upsert_account(aid, label=aid, session_file=str(p), enabled=True)
            set_channel_access(aid, "-100900", "accessible")

        self.auth_patch = patch("resolver.providers.telegram_router.authorized_account_ids", _allow_all)
        self.auth_patch.start()

    async def asyncTearDown(self) -> None:
        self.auth_patch.stop()
        await reset_telegram_router()
        _MESSAGE_CACHE.clear()
        _ENTITY_CACHE.clear()
        clear_file_size_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)
        set_memory_only_mode(False)

    def _wire_clients(self, client_a, client_b) -> TelegramAccountRouter:
        router = get_telegram_router()

        def factory(path, *_args):
            return client_a if path.endswith("acc_a.session") else client_b

        router._client_factory = factory
        return router

    async def test_history_and_metadata_fail_over_cleanly_on_single_account_loss(self) -> None:
        """Losing access on acc_a seamlessly fails over to acc_b without dropping history or file_size."""
        msg = _make_message(msg_id=42, doc_id="doc_42")
        client_a = MagicMock()
        client_a.is_connected = lambda: True
        client_a.get_entity = AsyncMock(side_effect=_ChannelPrivateError("Channel private on acc_a"))
        client_a.get_messages = AsyncMock(side_effect=_ChannelPrivateError("Channel private on acc_a"))

        async def _get_msgs(_entity, limit=50, offset_id=0, ids=None, **_kwargs):
            if ids is not None:
                return msg
            return [msg]

        client_b = MagicMock()
        client_b.is_connected = lambda: True
        client_b.get_entity = AsyncMock(return_value=SimpleNamespace(id=900, title="Shared Channel", restricted=False))
        client_b.get_messages = AsyncMock(side_effect=_get_msgs)
        client_b.download_media = AsyncMock(return_value=b"thumb-bytes")

        router = self._wire_clients(client_a, client_b)
        prov = tg.TelegramProvider()

        with patch("resolver.providers.telegram.is_channel_authorized", return_value=True), \
             patch("resolver.providers.telegram._get_config", return_value=None):
            batch = await prov.get_history_batch("-100900", limit=10)
            self.assertEqual(batch["message_count"], 1)
            self.assertEqual(len(batch["videos"]), 1)

            # acc_a should now be marked no_access for -100900 while acc_b remains accessible.
            acc_rows = {r.account_id: r.access_status for r in list_channel_access(channel_id="-100900")}
            self.assertEqual(acc_rows["acc_a"], "no_access")
            self.assertEqual(acc_rows["acc_b"], "accessible")

            # Also test single-call failover inside file_size and check_message_metadata when acc_a fails anew.
            set_channel_access("acc_a", "-100900", "accessible")
            router.handle_request_exception  # keep attribute lint clean
            router._channel_failures.clear()
            size = await prov.file_size("-100900:42:doc_42")
            self.assertEqual(size, 1_048_576)

            set_channel_access("acc_a", "-100900", "accessible")
            router._channel_failures.clear()
            status = await prov.check_message_metadata("-100900", 42, "doc_42")
            self.assertEqual(status, "available")

            set_channel_access("acc_a", "-100900", "accessible")
            router._channel_failures.clear()
            thumb = await prov._download_thumb_uncached("-100900:42:doc_42")
            self.assertEqual(thumb, b"thumb-bytes")

            # Both should also recover operation_latency_ms on acc_b.
            self.assertIsNotNone(router.get_account_metrics("acc_b")["operation_latency_ms"])

    async def test_flood_wait_never_fails_over_to_second_account(self) -> None:
        """FloodWaitError on acc_a MUST propagate without hopping to acc_b."""
        client_a = MagicMock()
        client_a.is_connected = lambda: True
        client_a.get_entity = AsyncMock(side_effect=_FloodWaitError(18))

        client_b = MagicMock()
        client_b.is_connected = lambda: True
        client_b.get_entity = AsyncMock(return_value=SimpleNamespace(id=900, title="Shared Channel", restricted=False))
        client_b.get_messages = AsyncMock(return_value=[_make_message(msg_id=50, doc_id="doc_50")])

        router = self._wire_clients(client_a, client_b)
        prov = tg.TelegramProvider()

        with patch("resolver.providers.telegram.is_channel_authorized", return_value=True), \
             patch("resolver.providers.telegram._get_config", return_value=None):
            with self.assertRaises(_FloodWaitError):
                await prov.get_history_batch("-100900", limit=10)

        client_b.get_entity.assert_not_called()
        metrics_a = router.get_account_metrics("acc_a")
        self.assertEqual(metrics_a["flood_wait_count"], 1)
        self.assertEqual(metrics_a["flood_wait_seconds_total"], 18)
        self.assertTrue(router.is_account_cooling_down("acc_a"))

    async def test_both_accounts_failing_propagates_without_leaking_leases(self) -> None:
        """When both acc_a and acc_b fail on history fetch, error propagates with 0 leaked leases."""
        client_a = MagicMock()
        client_a.is_connected = lambda: True
        client_a.get_entity = AsyncMock(side_effect=_ChannelPrivateError("acc_a denied"))

        client_b = MagicMock()
        client_b.is_connected = lambda: True
        client_b.get_entity = AsyncMock(side_effect=_ChannelPrivateError("acc_b denied"))

        router = self._wire_clients(client_a, client_b)
        prov = tg.TelegramProvider()

        with patch("resolver.providers.telegram.is_channel_authorized", return_value=True), \
             patch("resolver.providers.telegram._get_config", return_value=None):
            with self.assertRaises(_ChannelPrivateError):
                await prov.get_history_batch("-100900", limit=10)

        self.assertEqual(router.get_account_metrics("acc_a")["active_ops"], 0)
        self.assertEqual(router.get_account_metrics("acc_b")["active_ops"], 0)


if __name__ == "__main__":
    unittest.main()
