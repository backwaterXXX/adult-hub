"""Regression tests for Telegram channel access state, multi-account probing, and STRM suspension."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from common.managed_sources import canonical_channel_id, filter_playable_telegram_candidates
from common.migrations.m0017_telegram_channel_access_state import STATEMENTS as M0017_STATEMENTS, migration as m0017
from resolver import catalog_cache
from resolver.client_catalog import _build_visibility_conditions
from resolver.providers.telegram_account_store import (
    _MEMORY_ACCOUNTS,
    _MEMORY_CHANNEL_ACCESS,
    _MEMORY_CHANNEL_STATES,
    TelegramAccountRecord,
    TelegramChannelStateRecord,
    get_channel_access_state,
    list_channel_access,
    mark_channel_read_confirmed,
    save_channel_access_state,
    set_channel_access,
    set_memory_only_mode,
)
from resolver.providers.telegram_channel_access import (
    classify_telegram_access_exception,
    probe_channel_access_across_accounts,
)
from resolver.providers.telegram_message_cache import _DIALOG_WARMED
from resolver.providers.telegram_router import TelegramAccountRouter
from sync.duplicate_job_metadata import _availability_check
from sync.sync_orchestration import _should_skip_channel_before_sync, _sync_configured_channel
from sync.telegram_pipeline import TelegramSyncResult
from sync.telegram_unavailable import (
    _MANIFEST_NAME,
    _quarantine_folder,
    _recover_orphaned_quarantine,
    reconcile_channel_strm_exports,
    reconcile_telegram_channel,
)


class ChannelPrivateError(Exception):
    pass


class ChannelRestrictedError(Exception):
    pass


class FloodWaitError(Exception):
    def __init__(self, seconds: int):
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


class ServerError(Exception):
    pass


class PeerIdInvalidError(Exception):
    pass


class UserBannedInChannelError(Exception):
    pass


class _FakeConn:
    """Minimal in-memory SQL connection stub for STRM export and visibility tests."""

    def __init__(self):
        self.channel_access: dict[str, tuple[str, str]] = {}
        self.videos: dict[str, str] = {}
        self.video_sources: list[tuple[str, str, str, str, int]] = []
        self.synced_files: list[tuple[str, str]] = []
        self.quarantine: dict[str, tuple] = {}
        self.commits = 0

    def execute(self, sql: str, params=()):
        norm = " ".join(sql.strip().lower().split())
        if "from pg_tables" in norm:
            rows = [
                ("telegram_channel_access",),
                ("video_sources",),
                ("telegram_unavailable_quarantine",),
                ("video_duplicate_decisions",),
            ]
            return _FakeCursor(rows)
        if "select channel_id, status from telegram_channel_access" in norm:
            rows = [(ch, st) for ch, (st, _rc) in self.channel_access.items()]
            return _FakeCursor(rows)
        if "from telegram_channel_access where status in" in norm:
            rows = [
                (ch, rc) if "status, reason_code" not in norm else (ch, st, rc)
                for ch, (st, rc) in self.channel_access.items()
                if st in ("hidden", "withdrawn")
            ]
            return _FakeCursor(rows)
        if "select is_active from video_sources where video_id=%s and source_id=%s" in norm:
            vid_id, sid = params
            rows = [(a,) for v, s, _p, _c, a in self.video_sources if v == vid_id and s == sid]
            return _FakeCursor(rows)
        if "select source_id from video_sources where video_id=%s and is_active=0" in norm:
            vid_id = params[0]
            rows = [(s,) for v, s, _p, _c, a in self.video_sources if v == vid_id and a == 0]
            return _FakeCursor(rows)
        if "select source_id, channel_id from video_sources where video_id=%s and provider='telegram' and is_active=1 and source_id != %s" in norm:
            vid_id, self_id = params
            rows = [
                (sid, ch)
                for v_id, sid, prov, ch, active in self.video_sources
                if v_id == vid_id and prov == "telegram" and active == 1 and sid != self_id
            ]
            return _FakeCursor(rows)
        if "select source_id, channel_id from video_sources where video_id=%s and provider='telegram' and is_active=1 order by" in norm:
            vid_id = params[0]
            rows = [
                (sid, ch)
                for v_id, sid, prov, ch, active in self.video_sources
                if v_id == vid_id and prov == "telegram" and active == 1
            ]
            return _FakeCursor(rows)
        if "select 1 from videos where id=%s" in norm:
            return _FakeCursor([(1,)] if params[0] in self.videos else [])
        if "select video_id, files from telegram_unavailable_quarantine" in norm:
            rows = [
                (vid, q[7])
                for vid, q in self.quarantine.items()
                if q[4] == "quarantined" and str(q[8]).startswith("channel_unavailable:")
            ]
            return _FakeCursor(rows)
        if "delete from telegram_unavailable_quarantine where video_id=%s" in norm:
            self.quarantine.pop(params[0], None)
            return _FakeCursor([])
        if "select distinct v.id from videos v" in norm:
            rows = [(vid,) for vid in sorted(self.videos) if self.videos[vid] == "telegram"]
            return _FakeCursor(rows)
        if "select files from telegram_unavailable_quarantine where video_id=%s" in norm:
            q = self.quarantine.get(params[0])
            return _FakeCursor([(q[7],)] if q else [])
        if "select status from telegram_unavailable_quarantine where video_id=%s" in norm or "select status, last_error from telegram_unavailable_quarantine where video_id=%s" in norm:
            q = self.quarantine.get(params[0])
            if not q:
                return _FakeCursor([])
            return _FakeCursor([(q[4],)] if "last_error" not in norm else [(q[4], q[8])])
        if "select file_path from synced_files where video_id=%s" in norm:
            rows = [(fp,) for fp, vid in self.synced_files if vid == params[0]]
            return _FakeCursor(rows)
        if "insert into telegram_unavailable_quarantine" in norm:
            if "values (%s, %s, %s, %s, 'quarantined'" in norm:
                vid, ch, mid, uid, ts, files_json, last_err = params
                self.quarantine[vid] = (vid, ch, mid, uid, "quarantined", 2, ts, json.loads(files_json), last_err)
            elif "values (%s, %s, %s, %s, 'suspect'" in norm:
                vid, ch, mid, uid, misses, ts = params
                self.quarantine[vid] = (vid, ch, mid, uid, "suspect", misses, ts, [], "")
            else:
                vid, ch, mid, uid, status, misses, ts, files_json = params
                self.quarantine[vid] = (vid, ch, mid, uid, status, misses, ts, json.loads(files_json), "")
            return _FakeCursor([])
        if "select 1 from telegram_unavailable_quarantine where video_id=%s" in norm:
            return _FakeCursor([(1,)] if params[0] in self.quarantine else [])
        if "select 1 from video_duplicate_decisions" in norm:
            return _FakeCursor([])
        if "update video_sources set is_active=0" in norm:
            vid_id, sid = params
            self.video_sources = [
                (v, s, p, c, 0 if (v == vid_id and s == sid) else a)
                for v, s, p, c, a in self.video_sources
            ]
            return _FakeCursor([])
        if "from videos v left join telegram_unavailable_quarantine q" in norm:
            p_a, p_b, current_ids, _now, _lim = params
            pref_a = p_a[:-1]
            pref_b = p_b[:-1]
            rows = []
            for vid in sorted(self.videos):
                if (vid.startswith(pref_a) or vid.startswith(pref_b)) and vid not in current_ids:
                    q = self.quarantine.get(vid)
                    rows.append((vid, q[4] if q else None, q[5] if q else None, q[7] if q else None))
            return _FakeCursor(rows)
        return _FakeCursor([])

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _FakeCursor:
    def __init__(self, rows):
        self._rows = list(rows)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class TestTelegramChannelAccessPlan(unittest.TestCase):
    def setUp(self):
        set_memory_only_mode(True)
        _MEMORY_ACCOUNTS.clear()
        _MEMORY_CHANNEL_ACCESS.clear()
        _MEMORY_CHANNEL_STATES.clear()
        _DIALOG_WARMED.clear()
        catalog_cache.clear_query_caches()
        _MEMORY_ACCOUNTS["acc_a"] = TelegramAccountRecord(account_id="acc_a", label="Account A", enabled=True)
        _MEMORY_ACCOUNTS["acc_b"] = TelegramAccountRecord(account_id="acc_b", label="Account B", enabled=True)
        self.router = TelegramAccountRouter()
        self.channel = "-1001618765010"
        self.canon = canonical_channel_id(self.channel)
        self.post_sample = self.enterContext(patch(
            "resolver.providers.telegram_channel_access._sample_known_video_posts", return_value=(),
        ))

    def tearDown(self):
        _MEMORY_ACCOUNTS.clear()
        _MEMORY_CHANNEL_ACCESS.clear()
        _MEMORY_CHANNEL_STATES.clear()
        _DIALOG_WARMED.clear()
        catalog_cache.clear_query_caches()

    def test_migration_0017_metadata_and_legacy_denial_recheck_sql(self):
        self.assertEqual(m0017.version, 17)
        joined = "\n".join(M0017_STATEMENTS)
        self.assertIn("recheck_required", joined)
        self.assertIn("reason_code", joined)
        self.assertIn("legacy_unverified_denial", joined)
        self.assertIn("CREATE TABLE IF NOT EXISTS public.telegram_channel_access", joined)

    def test_error_classification_never_infers_channel_wide_from_channel_private_or_missing_entity(self):
        st, code, cw, msg = classify_telegram_access_exception(ChannelPrivateError("CHANNEL_PRIVATE"))
        self.assertEqual((st, code, cw), ("no_access", "channel_private_unknown", False))
        self.assertIn("reason unknown", msg)

        st2, code2, cw2, _ = classify_telegram_access_exception(
            ValueError("Could not find the input entity for PeerChannel(channel_id=1618765010)")
        )
        self.assertEqual((st2, code2, cw2), ("unknown", "entity_unresolved", False))

        st3, code3, cw3, _ = classify_telegram_access_exception(ChannelRestrictedError("restricted"))
        self.assertEqual((st3, code3, cw3), ("no_access", "channel_restricted", True))

    def test_two_accounts_denial_on_a_success_on_b_and_cold_session_dialog_refresh(self):
        client_a = AsyncMock()
        client_a.get_entity = AsyncMock(side_effect=ChannelPrivateError("CHANNEL_PRIVATE"))
        client_a.get_dialogs = AsyncMock(return_value=[])

        entity_b = types.SimpleNamespace(id=1618765010, restricted=False)
        client_b = AsyncMock()
        # Cold session: first get_entity fails with unresolved entity, then dialog warmup
        # (both regular and archived) populates cache and second get_entity succeeds.
        client_b.get_entity = AsyncMock(
            side_effect=[ValueError("Could not find the input entity for PeerChannel(1618765010)"), entity_b]
        )
        client_b.get_dialogs = AsyncMock(return_value=[])
        client_b.get_messages = AsyncMock(return_value=[types.SimpleNamespace(id=1)])

        async def fake_get_client(account_id: str):
            return client_a if account_id == "acc_a" else client_b

        with patch.object(self.router, "get_client_for_account", side_effect=fake_get_client), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            report = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router))

        self.assertEqual(report["status"], "accessible")
        self.assertEqual(report["channel_status"], "accessible")
        # Both regular and archived dialogs were refreshed for cold client_b
        self.assertEqual(client_b.get_dialogs.await_count, 2)
        archived_flags = [call.kwargs["archived"] for call in client_b.get_dialogs.await_args_list]
        self.assertEqual(archived_flags, [False, True])

        # Canonical key shared for both -1001618765010 and 1618765010
        acc_records = {r.account_id: r for r in list_channel_access(channel_id="1618765010")}
        self.assertEqual(acc_records["acc_a"].access_status, "no_access")
        self.assertEqual(acc_records["acc_a"].reason_code, "channel_private_unknown")
        self.assertEqual(acc_records["acc_b"].access_status, "accessible")

    def test_timeout_flood_wait_and_unresolved_entity_preserve_last_confirmed_state(self):
        entity_ok = types.SimpleNamespace(id=1618765010, restricted=False)
        client_ok = AsyncMock()
        client_ok.get_entity = AsyncMock(return_value=entity_ok)
        client_ok.get_messages = AsyncMock(return_value=[types.SimpleNamespace(id=1)])

        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_ok)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            first = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router))
        self.assertEqual(first["channel_status"], "accessible")

        # Now acc_a times out and acc_b hits FloodWait -> must preserve 'accessible'
        client_timeout = AsyncMock()
        client_timeout.get_entity = AsyncMock(side_effect=TimeoutError("timed out"))
        client_flood = AsyncMock()
        client_flood.get_entity = AsyncMock(side_effect=FloodWaitError(120))

        async def fake_get_client(account_id: str):
            return client_timeout if account_id == "acc_a" else client_flood

        t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        with patch.object(self.router, "get_client_for_account", side_effect=fake_get_client), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            second = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0))

        self.assertEqual(second["channel_status"], "accessible")
        state = get_channel_access_state(self.canon)
        self.assertEqual(state.status, "accessible")
        self.assertEqual(state.consecutive_full_denials, 0)
        self.assertGreaterEqual((state.next_retry_at - t0).total_seconds(), 300)

    def test_empty_video_history_requires_two_confirmations_and_recovers_on_video(self):
        self.post_sample.return_value = (31, 24, 17)
        clients = {account: AsyncMock() for account in ("acc_a", "acc_b")}
        for client in clients.values():
            client.get_entity.return_value = types.SimpleNamespace(id=1618765010, restricted=False)

        async def missing(_entity, *, ids=None, **_kwargs):
            return [None] * len(ids) if ids else []

        for client in clients.values():
            client.get_messages.side_effect = missing
        first_at = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
        save_channel_access_state(TelegramChannelStateRecord(channel_id=self.canon, status="accessible"))
        with patch.object(self.router, "get_client_for_account", side_effect=clients.get), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids",
                   AsyncMock(return_value=list(clients))):
            def probe(minutes):
                return asyncio.run(probe_channel_access_across_accounts(
                    self.channel, router=self.router, now=first_at+timedelta(minutes=minutes),
                ))

            self.assertEqual(probe(0)["channel_status"], "accessible")
            self.assertEqual(probe(29)["channel_status"], "accessible")
            clients["acc_b"].get_messages.side_effect = TimeoutError()
            self.assertEqual(probe(60)["channel_status"], "accessible")
            self.assertEqual(get_channel_access_state(self.canon).consecutive_full_denials, 1)
            clients["acc_b"].get_messages.side_effect = missing
            hidden = probe(75)
            self.assertEqual(hidden["channel_status"], "hidden")
            self.assertEqual(hidden["reason_code"], "empty_media_confirmed")
            self.post_sample.return_value = ()
            self.assertEqual(probe(100)["channel_status"], "hidden")
            clients["acc_b"].get_messages.side_effect = None
            clients["acc_b"].get_messages.return_value = [types.SimpleNamespace(id=32)]
            self.assertEqual(probe(140)["channel_status"], "accessible")
            self.assertEqual(get_channel_access_state(self.canon).consecutive_full_denials, 0)

    def test_failed_confirmation_of_empty_head_keeps_sync_cleanup_disabled(self):
        from sync import sync as sync_core

        for head, state in (
            (False, None), (None, None), (None, ("accessible", "empty_media_confirmed", "", None, None)),
        ):
            with self.subTest(head=head):
                source = types.SimpleNamespace(id=self.channel)
                sync_pass = types.SimpleNamespace(
                    conn=MagicMock(), collected={}, sync_mode="scheduled", source_warnings={},
                    source_error_details={}, providers_succeeded=set(),
                )
                with patch.object(sync_core, "sync_telegram_channel_pipeline",
                                  return_value=TelegramSyncResult([], head_has_videos=head)), \
                     patch("sync.sync_orchestration._channel_access_row", return_value=state), \
                     patch("sync.sync_orchestration._probe_channel_via_resolver", return_value={
                         "status": "unknown", "channel_status": "accessible", "reason_code": "timeout",
                     }) as check, patch("sync.sync_orchestration._reconcile_channel_availability") as reconcile:
                    _sync_configured_channel(sync_pass, source, availability_active=True)
                check.assert_called_once_with(self.channel)
                reconcile.assert_not_called()
                self.assertFalse(sync_pass.providers_succeeded)
                self.assertEqual(sync_pass.source_warnings[f"telegram:{self.channel}"], ["timeout"])

    def test_two_full_denials_one_hour_apart_hide_channel_and_first_read_restores_and_clears_cache(self):
        client_denied = AsyncMock()
        client_denied.get_entity = AsyncMock(side_effect=ChannelPrivateError("CHANNEL_PRIVATE"))

        t0 = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_denied)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            r1 = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0))
            self.assertNotEqual(r1["channel_status"], "hidden")
            self.assertEqual(get_channel_access_state(self.canon).consecutive_full_denials, 1)

            # Too soon (30 min later): must not hide yet
            r_early = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0 + timedelta(minutes=30)))
            self.assertNotEqual(r_early["channel_status"], "hidden")

            # Seed cache to verify invalidation when channel transitions to hidden
            cache_key = ("db", "browse", "p1")
            catalog_cache.catalog_result_cache_put(cache_key, {"items": [1]})
            self.assertIsNotNone(catalog_cache.catalog_result_cache_get(cache_key))

            # Second full denial >= 1 hour later -> hides channel and invalidates cache
            r2 = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0 + timedelta(hours=1, minutes=1)))
            self.assertEqual(r2["channel_status"], "hidden")
            self.assertIsNone(catalog_cache.catalog_result_cache_get(cache_key))

        # First confirmed read restores access and invalidates cache
        catalog_cache.catalog_result_cache_put(cache_key, {"items": []})
        entity_ok = types.SimpleNamespace(id=1618765010, restricted=False)
        client_ok = AsyncMock()
        client_ok.get_entity = AsyncMock(return_value=entity_ok)
        client_ok.get_messages = AsyncMock(return_value=[types.SimpleNamespace(id=1)])

        async def fake_restore_client(account_id: str):
            return client_ok if account_id == "acc_b" else client_denied

        with patch.object(self.router, "get_client_for_account", side_effect=fake_restore_client), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            r3 = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0 + timedelta(hours=2)))
        self.assertEqual(r3["channel_status"], "accessible")
        self.assertIsNone(catalog_cache.catalog_result_cache_get(cache_key))

    def test_confirmed_channel_wide_restriction_withdraws_channel(self):
        restricted_entity = types.SimpleNamespace(
            id=1618765010,
            restricted=True,
            restriction_reason=[types.SimpleNamespace(platform="all", reason="terms", text="blocked")],
        )
        client_restricted = AsyncMock()
        client_restricted.get_entity = AsyncMock(return_value=restricted_entity)
        client_restricted.get_messages = AsyncMock(side_effect=ChannelRestrictedError("CHANNEL_RESTRICTED"))
        client_restricted.get_messages = AsyncMock(side_effect=ChannelRestrictedError("CHANNEL_RESTRICTED"))

        t0 = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_restricted)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            res = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0))

        self.assertEqual(res["channel_status"], "withdrawn")
        self.assertEqual(res["reason_code"], "channel_restricted")
        state = get_channel_access_state(self.canon)
        self.assertEqual(state.status, "withdrawn")
        self.assertIsNotNone(state.withdrawn_at)

    def test_sensitive_all_platform_flag_still_runs_history_read_and_one_success_overrides_restriction(self):
        sensitive_entity = types.SimpleNamespace(
            id=1618765010,
            restricted=True,
            restriction_reason=[types.SimpleNamespace(platform="all", reason="sensitive", text="age-gated")],
        )
        client_sensitive_ok = AsyncMock()
        client_sensitive_ok.get_entity = AsyncMock(return_value=sensitive_entity)
        client_sensitive_ok.get_messages = AsyncMock(return_value=[types.SimpleNamespace(id=1)])

        # 1. Sensitive all-platform flag with readable history -> accessible (never withdrawn)
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_sensitive_ok)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            res = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router))
        self.assertEqual(res["channel_status"], "accessible")
        self.assertIsNone(get_channel_access_state(self.canon).withdrawn_at)
        self.assertEqual(client_sensitive_ok.get_messages.await_count, 2)

        # 2. Sensitive all-platform flag + denied read -> NOT global retirement (hidden/denial only, not withdrawn)
        client_sensitive_denied = AsyncMock()
        client_sensitive_denied.get_entity = AsyncMock(return_value=sensitive_entity)
        client_sensitive_denied.get_messages = AsyncMock(side_effect=ChannelPrivateError("CHANNEL_PRIVATE"))
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_sensitive_denied)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            res_sens_denied = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router))
        self.assertNotEqual(res_sens_denied["channel_status"], "withdrawn")

        # 3. Account A sees ChannelRestrictedError, Account B succeeds -> one eligible account succeeding overrides!
        client_a_restricted = AsyncMock()
        client_a_restricted.get_entity = AsyncMock(side_effect=ChannelRestrictedError("restricted"))

        async def fake_mixed(account_id: str):
            return client_a_restricted if account_id == "acc_a" else client_sensitive_ok

        with patch.object(self.router, "get_client_for_account", side_effect=fake_mixed), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            res_mixed = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router))
        self.assertEqual(res_mixed["channel_status"], "accessible")
        self.assertIsNone(get_channel_access_state(self.canon).withdrawn_at)

    def test_ambiguous_or_platform_restricted_flag_alone_does_not_withdraw_readable_channel(self):
        platform_restricted = types.SimpleNamespace(
            id=1618765010,
            restricted=True,
            restriction_reason=[types.SimpleNamespace(platform="ios", reason="appstore", text="ios only")],
        )
        client = AsyncMock()
        client.get_entity = AsyncMock(return_value=platform_restricted)
        client.get_messages = AsyncMock(return_value=[types.SimpleNamespace(id=1)])

        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            res = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router))

        self.assertEqual(res["channel_status"], "accessible")
        self.assertIsNone(get_channel_access_state(self.canon).withdrawn_at)

    def test_strm_suspension_multi_source_backup_and_restart_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = Path(tmp) / "media"
            quarantine_dir = Path(tmp) / "quarantine"
            media_dir.mkdir()
            quarantine_dir.mkdir()

            vid_single = "telegram:-100111:10:u1"
            vid_multi = "telegram:-100111:20:u2"
            vid_multi_backup = "telegram:-100222:30:u3"

            strm_single = media_dir / "single.strm"
            strm_multi = media_dir / "multi.strm"
            strm_single.write_text("http://resolver/admin/play/1\n", encoding="utf-8")
            strm_multi.write_text("http://resolver/admin/play/2\n", encoding="utf-8")

            conn = _FakeConn()
            conn.videos[vid_single] = "telegram"
            conn.videos[vid_multi] = "telegram"
            conn.synced_files.append(("single.strm", vid_single))
            conn.synced_files.append(("multi.strm", vid_multi))
            conn.video_sources.append((vid_multi, vid_multi, "telegram", "-100111", 1))
            conn.video_sources.append((vid_multi, vid_multi_backup, "telegram", "-100222", 1))
            conn.channel_access["111"] = ("withdrawn", "channel_restricted")
            conn.channel_access["222"] = ("accessible", "")

            logger = logging.getLogger("test_strm")
            out = reconcile_channel_strm_exports(conn, media_dir, quarantine_dir, logger, now=1000)
            self.assertEqual(out["quarantined"], 1)
            # Single-source video moved outside export dir; multi-source video kept!
            self.assertFalse(strm_single.exists())
            self.assertTrue(strm_multi.exists())

            # When channel 111 recovers, single-source video's .strm is restored
            conn.channel_access["111"] = ("accessible", "")
            out2 = reconcile_channel_strm_exports(conn, media_dir, quarantine_dir, logger, now=1100)
            self.assertEqual(out2["restored"], 1)
            self.assertTrue(strm_single.exists())

            # Restart recovery: simulate crash after moving file & writing manifest before DB write
            folder = _quarantine_folder(quarantine_dir, vid_single)
            folder.mkdir(parents=True, exist_ok=True)
            moved_dst = folder / "single.strm"
            strm_single.replace(moved_dst)
            (folder / _MANIFEST_NAME).write_text(
                json.dumps({"video_id": vid_single, "files": [{"source": str(strm_single), "quarantine": str(moved_dst)}]}),
                encoding="utf-8",
            )
            self.assertFalse(strm_single.exists())
            restored_count = _recover_orphaned_quarantine(conn, quarantine_dir, logger)
            self.assertEqual(restored_count, 1)
            self.assertTrue(strm_single.exists())

            # Backup channel works, but specific post disappeared -> missing post deactivates source
            # or quarantines when no other working copy remains
            conn.videos[vid_multi_backup] = "telegram"
            conn.synced_files.append(("multi_b.strm", vid_multi_backup))
            (media_dir / "multi_b.strm").write_text("http://resolver/admin/play/3\n", encoding="utf-8")
            conn.quarantine[vid_multi_backup] = (vid_multi_backup, "-100222", 30, "u3", "suspect", 1, 900, [], "")
            rec_out = reconcile_telegram_channel(
                conn, "-100222", media_dir, quarantine_dir,
                "http://resolver", lambda *_a, **_kw: {"status": "missing"},
                logger, current_video_ids=set(), limit=10, now=100000,
            )
            self.assertEqual(rec_out["quarantined"], 1)
            self.assertFalse((media_dir / "multi_b.strm").exists())

    def test_unresolved_ids_and_banned_error_classification_and_permanent_withdrawal(self):
        st_id, code_id, cw_id, _ = classify_telegram_access_exception(PeerIdInvalidError("PEER_ID_INVALID"))
        self.assertEqual((st_id, code_id, cw_id), ("unknown", "entity_unresolved", False))

        st_ban, code_ban, cw_ban, _ = classify_telegram_access_exception(UserBannedInChannelError("BANNED"))
        self.assertEqual((st_ban, code_ban, cw_ban), ("no_access", "account_read_banned", False))

        # Two full rounds of PeerIdInvalidError must NOT hide an accessible channel
        client_peer_err = AsyncMock()
        client_peer_err.get_entity = AsyncMock(side_effect=PeerIdInvalidError("PEER_ID_INVALID"))
        t0 = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_peer_err)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            r1 = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0))
            r2 = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0 + timedelta(hours=2)))
        self.assertNotEqual(r1["channel_status"], "hidden")
        self.assertNotEqual(r2["channel_status"], "hidden")

        # Once withdrawn, a subsequent probe must NOT clear withdrawal
        restricted_entity = types.SimpleNamespace(
            id=1618765010,
            restricted=True,
            restriction_reason=[types.SimpleNamespace(platform="all", reason="terms", text="blocked")],
        )
        client_restricted = AsyncMock()
        client_restricted.get_entity = AsyncMock(return_value=restricted_entity)
        client_restricted.get_messages = AsyncMock(side_effect=ChannelRestrictedError("CHANNEL_RESTRICTED"))
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_restricted)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            w_res = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0 + timedelta(hours=3)))
        self.assertEqual(w_res["channel_status"], "withdrawn")

        ok_entity = types.SimpleNamespace(id=1618765010, restricted=False)
        client_ok = AsyncMock()
        client_ok.get_entity = AsyncMock(return_value=ok_entity)
        client_ok.get_messages = AsyncMock(return_value=[types.SimpleNamespace(id=1)])
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_ok)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            after = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0 + timedelta(hours=4)))
        self.assertEqual(after["channel_status"], "withdrawn")

    def test_save_channel_access_state_raises_on_db_failure_instead_of_masking_in_memory(self):
        set_memory_only_mode(False)
        try:
            with patch("resolver.providers.telegram_account_store._write_connection", side_effect=RuntimeError("db down")), \
                 patch("resolver.providers.telegram_account_store.get_channel_access_state", return_value=None):
                with self.assertRaises(RuntimeError):
                    save_channel_access_state(TelegramChannelStateRecord(channel_id=self.channel, status="withdrawn"))
            self.assertNotIn(self.canon, _MEMORY_CHANNEL_STATES)
        finally:
            set_memory_only_mode(True)

    def test_backup_deactivation_and_later_backup_loss_plus_metadata_only_check_and_playback_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = Path(tmp) / "media"
            quarantine_dir = Path(tmp) / "quarantine"
            media_dir.mkdir()
            quarantine_dir.mkdir()

            vid_primary = "telegram:-100111:10:u1"
            vid_backup = "telegram:-100222:20:u2"
            strm = media_dir / "scene.strm"
            strm.write_text("http://resolver/admin/play/scene\n", encoding="utf-8")

            conn = _FakeConn()
            conn.videos[vid_primary] = "telegram"
            conn.synced_files.append(("scene.strm", vid_primary))
            conn.video_sources.append((vid_primary, vid_primary, "telegram", "-100111", 1))
            conn.video_sources.append((vid_primary, vid_backup, "telegram", "-100222", 1))
            conn.channel_access["111"] = ("accessible", "")
            conn.channel_access["222"] = ("accessible", "")
            conn.quarantine[vid_primary] = (vid_primary, "-100111", 10, "u1", "suspect", 1, 900, [], "")

            logger = logging.getLogger("test_backup_deact")
            # Primary post missing, backup is accessible -> deactivates primary source only, keeps .strm
            out = reconcile_telegram_channel(
                conn, "-100111", media_dir, quarantine_dir,
                "http://resolver", lambda *_a, **_kw: {"status": "missing"},
                logger, current_video_ids=set(), limit=10, now=100000,
            )
            self.assertEqual(out["quarantined"], 0)
            self.assertTrue(strm.exists())

            # Playback filter excludes deactivated primary and selects accessible backup
            cands = filter_playable_telegram_candidates(
                conn, vid_primary, [vid_primary, vid_backup],
                {"video_sources", "telegram_channel_access"},
            )
            self.assertEqual(cands, [vid_backup])

            # Backup channel becomes hidden -> now no working source remains, so .strm is suspended
            conn.channel_access["222"] = ("hidden", "channel_private_unknown")
            out2 = reconcile_channel_strm_exports(conn, media_dir, quarantine_dir, logger, now=100500)
            self.assertEqual(out2["quarantined"], 1)
            self.assertFalse(strm.exists())

            # Metadata-only availability_check confirms backup when channel 222 recovers, without probe_stream
            conn.channel_access["222"] = ("accessible", "")
            conn.video_sources = [
                (v, s, p, c, 1 if s == vid_backup else a)
                for v, s, p, c, a in conn.video_sources
            ]
            services = types.SimpleNamespace(
                probe_stream_detailed=MagicMock(side_effect=AssertionError("must not read media bytes")),
                probe_stream=MagicMock(side_effect=AssertionError("must not read media bytes")),
                resolver_api_url="http://resolver",
            )
            with patch("sync.duplicate_job_metadata._core") as mock_core:
                mock_core.time.time.return_value = 100600
                mock_core.RESOLVER_API_URL = "http://resolver"
                mock_core.fetch_json_with_retry = MagicMock(return_value={"status": "available"})
                mock_core.logger = logger
                res = _availability_check(
                    conn, "job-1", {"video_ids": [vid_primary], "metadata_only": True}, services
                )
            self.assertEqual(res["counts"]["available"], 1)
            self.assertTrue(strm.exists())
            services.probe_stream.assert_not_called()

    def test_visibility_sql_requires_accessible_backup_and_sync_defers_retry_window(self):
        conds, _ = _build_visibility_conditions(
            {"videos", "video_sources", "telegram_channel_access", "telegram_unavailable_quarantine"},
            {"id", "playable", "duration"},
            table_alias="v",
        )
        joined = "\n".join(conds)
        self.assertIn("tca2.status = 'accessible'", joined)
        self.assertIn("vs_self.is_active = 0", joined)

        # _should_skip_channel_before_sync defers any status with future next_retry_at
        future_retry = datetime.now(timezone.utc) + timedelta(minutes=10)
        sp = types.SimpleNamespace(
            conn=MagicMock(),
            source_warnings={},
            source_error_details={},
        )
        ch = types.SimpleNamespace(id="-1001618765010")
        with patch("sync.sync_orchestration._channel_access_row", return_value=("unknown", "flood_wait", "FloodWait", future_retry, None)):
            self.assertTrue(_should_skip_channel_before_sync(sp, ch))
        self.assertIn("telegram:-1001618765010", sp.source_warnings)

    def test_confirmed_sync_resets_stale_denial_counter_and_single_denial_does_not_defer_accessible_channel(self):
        ok_entity = types.SimpleNamespace(id=1618765010, restricted=False)
        client_ok = AsyncMock()
        client_ok.get_entity = AsyncMock(return_value=ok_entity)
        client_ok.get_messages = AsyncMock(return_value=[types.SimpleNamespace(id=1)])

        t0 = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_ok)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0))

        client_denied = AsyncMock()
        client_denied.get_entity = AsyncMock(side_effect=ChannelPrivateError("CHANNEL_PRIVATE"))
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_denied)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            r1 = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0 + timedelta(minutes=5)))

        # Accessible channel keeps 'accessible' and has next_retry_at=None (not blocked for 1h)
        self.assertEqual(r1["channel_status"], "accessible")
        st1 = get_channel_access_state(self.canon)
        self.assertEqual(st1.consecutive_full_denials, 1)
        self.assertIsNone(st1.next_retry_at)

        # Normal sync confirms read -> resets denial counter
        mark_channel_read_confirmed(self.channel)
        self.assertEqual(get_channel_access_state(self.canon).consecutive_full_denials, 0)

        # Single denial days later starts fresh at 1, does NOT hide
        with patch.object(self.router, "get_client_for_account", AsyncMock(return_value=client_denied)), \
             patch("resolver.providers.telegram_channel_access.authorized_account_ids", AsyncMock(return_value=["acc_a", "acc_b"])):
            r2 = asyncio.run(probe_channel_access_across_accounts(self.channel, router=self.router, now=t0 + timedelta(days=4)))
        self.assertEqual(r2["channel_status"], "accessible")
        self.assertEqual(get_channel_access_state(self.canon).consecutive_full_denials, 1)

    def test_injected_crash_during_production_quarantine_move_recovers_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = Path(tmp) / "media"
            quarantine_dir = Path(tmp) / "quarantine"
            media_dir.mkdir()
            quarantine_dir.mkdir()

            vid = "telegram:-100111:10:u1"
            strm = media_dir / "scene.strm"
            jpg = media_dir / "scene.jpg"
            strm.write_text("http://resolver/admin/play/scene\n", encoding="utf-8")
            jpg.write_bytes(b"jpg")

            conn = _FakeConn()
            conn.videos[vid] = "telegram"
            conn.synced_files.append(("scene.strm", vid))
            conn.channel_access["111"] = ("withdrawn", "channel_restricted")

            import shutil as _real_shutil
            move_calls = 0

            def flaky_move(src, dst):
                nonlocal move_calls
                move_calls += 1
                if move_calls == 2:
                    raise RuntimeError("simulated power loss mid-move")
                return _real_shutil.move(src, dst)

            logger = logging.getLogger("test_crash")
            with patch("sync.telegram_unavailable.shutil.move", side_effect=flaky_move):
                out = reconcile_channel_strm_exports(conn, media_dir, quarantine_dir, logger, now=1000)

            self.assertEqual(out["errors"], 1)
            # Atomic manifest + rollback restored the already-moved .strm immediately
            self.assertTrue(strm.exists())
            self.assertTrue(jpg.exists())
            self.assertNotIn(vid, conn.quarantine)

    def test_metadata_only_check_requires_two_misses_and_promotes_confirmed_backup_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            media_dir = Path(tmp) / "media"
            quarantine_dir = Path(tmp) / "quarantine"
            media_dir.mkdir()
            quarantine_dir.mkdir()

            vid = "telegram:-100111:10:u1"
            vid_backup = "telegram:-100222:20:u2"
            conn = _FakeConn()
            conn.videos[vid] = "telegram"
            conn.video_sources.append((vid, vid_backup, "telegram", "-100222", 1))
            conn.channel_access["111"] = ("hidden", "channel_private_unknown")
            # Backup channel 222 starts unconfirmed (no row in telegram_channel_access)

            services = types.SimpleNamespace(
                probe_stream_detailed=None,
                probe_stream=MagicMock(side_effect=AssertionError("must not read media bytes")),
                resolver_api_url="http://resolver",
            )
            logger = logging.getLogger("test_meta_only")
            with patch("sync.duplicate_job_metadata._core") as mock_core:
                mock_core.time.time.return_value = 1000
                mock_core.RESOLVER_API_URL = "http://resolver"
                mock_core.logger = logger
                # 1st miss -> suspect only, source stays active!
                mock_core.fetch_json_with_retry = MagicMock(return_value={"status": "missing"})
                r1 = _availability_check(conn, "j1", {"video_ids": [vid], "metadata_only": True}, services)
                self.assertEqual(r1["counts"]["unknown"], 1)
                self.assertEqual(conn.video_sources[0][4], 1)

                # Transient error -> does NOT increment miss count or disable source
                mock_core.fetch_json_with_retry = MagicMock(side_effect=TimeoutError("timeout"))
                r_tr = _availability_check(conn, "j2", {"video_ids": [vid], "metadata_only": True}, services)
                self.assertEqual(r_tr["counts"]["unknown"], 1)
                self.assertEqual(conn.quarantine[vid][5], 1)

                # Later confirmed available -> promotes channel 222 to 'accessible'
                mock_core.fetch_json_with_retry = MagicMock(return_value={"status": "available"})
                r_ok = _availability_check(conn, "j3", {"video_ids": [vid], "metadata_only": True}, services)
                self.assertEqual(r_ok["counts"]["available"], 1)
                self.assertEqual(get_channel_access_state("222").status, "accessible")


try:
    from pg_helper import PgTestCase
except ImportError:
    PgTestCase = None


if PgTestCase is not None:
    class TestTelegramChannelAccessPostgresIntegration(PgTestCase):
        """Real PostgreSQL visibility, favorites, playback, and STRM transitions."""

        def test_postgres_visibility_favorites_playback_and_strm_transitions(self):
            from resolver.client_catalog import _build_visibility_conditions
            from common import db

            vid_single = "telegram:-100111:10:u1"
            vid_multi = "telegram:-100111:20:u2"
            vid_backup = "telegram:-100222:30:u3"

            with tempfile.TemporaryDirectory() as tmp:
                media_dir = Path(tmp) / "media"
                quarantine_dir = Path(tmp) / "quarantine"
                media_dir.mkdir()
                quarantine_dir.mkdir()
                strm_single = media_dir / "single.strm"
                strm_multi = media_dir / "multi.strm"
                strm_single.write_text("http://resolver/admin/play/1\n", encoding="utf-8")
                strm_multi.write_text("http://resolver/admin/play/2\n", encoding="utf-8")

                with self.conn:
                    self.conn.execute(
                        "INSERT INTO videos (id, provider, title, duration, first_seen, playable) VALUES "
                        "(%s, 'telegram', 'Single Video', 600, CURRENT_TIMESTAMP, 1), "
                        "(%s, 'telegram', 'Multi Video', 600, CURRENT_TIMESTAMP, 1)",
                        (vid_single, vid_multi),
                    )
                    self.conn.execute(
                        "INSERT INTO synced_files (file_path, video_id) VALUES (%s, %s), (%s, %s)",
                        ("single.strm", vid_single, "multi.strm", vid_multi),
                    )
                    self.conn.execute(
                        "INSERT INTO video_sources (video_id, source_id, provider, provider_ref, source_url, channel_id, priority, is_active, created_at) VALUES "
                        "(%s, %s, 'telegram', %s, '', '-100111', 1, 1, to_timestamp(1000)), "
                        "(%s, %s, 'telegram', %s, '', '-100111', 1, 1, to_timestamp(1000)), "
                        "(%s, %s, 'telegram', %s, '', '-100222', 2, 1, to_timestamp(1000))",
                        (vid_single, vid_single, vid_single, vid_multi, vid_multi, vid_multi, vid_multi, vid_backup, vid_backup),
                    )
                    self.conn.execute(
                        "INSERT INTO telegram_channel_access (channel_id, status, reason_code) VALUES "
                        "('111', 'hidden', 'channel_private_unknown'), "
                        "('222', 'accessible', '')"
                    )

                tables = db.table_names(self.conn)
                cols = set(db.table_columns(self.conn, "videos"))
                conds, params = _build_visibility_conditions(tables, cols, table_alias="v")
                visible = [
                    r[0]
                    for r in self.conn.execute(
                        f"SELECT v.id FROM videos v WHERE {' AND '.join(conds)} ORDER BY v.id",
                        params,
                    ).fetchall()
                ]
                self.assertEqual(visible, [vid_multi])

                cands = filter_playable_telegram_candidates(self.conn, vid_multi, [vid_multi, vid_backup], tables)
                self.assertEqual(cands, [vid_backup])

                logger = logging.getLogger("test_pg_strm")
                out = reconcile_channel_strm_exports(self.conn, media_dir, quarantine_dir, logger, now=2000)
                self.assertEqual(out["quarantined"], 1)
                self.assertFalse(strm_single.exists())
                self.assertTrue(strm_multi.exists())

                # Backup channel also becomes hidden -> multi video disappears and STRM suspends
                with self.conn:
                    self.conn.execute("UPDATE telegram_channel_access SET status='hidden' WHERE channel_id='222'")
                visible_after = [
                    r[0]
                    for r in self.conn.execute(
                        f"SELECT v.id FROM videos v WHERE {' AND '.join(conds)} ORDER BY v.id",
                        params,
                    ).fetchall()
                ]
                self.assertEqual(visible_after, [])
                out2 = reconcile_channel_strm_exports(self.conn, media_dir, quarantine_dir, logger, now=2100)
                self.assertEqual(out2["quarantined"], 1)
                self.assertFalse(strm_multi.exists())

        def test_postgres_channel_access_store_roundtrip_and_confirmed_read_reset(self):
            from resolver.providers.telegram_account_store import (
                create_account,
                get_channel_access_state,
                list_channel_access,
                mark_channel_read_confirmed,
                save_channel_access_state,
                set_channel_access,
            )

            set_memory_only_mode(False)
            now_dt = datetime(2026, 11, 29, 13, 10, 0, tzinfo=timezone.utc)
            with self.conn:
                self.conn.execute(
                    "INSERT INTO telegram_accounts (account_id, label, enabled, session_file) "
                    "VALUES ('pg_acc_a', 'PG A', true, '/tmp/pg_a.session')"
                )

            set_channel_access(
                "pg_acc_a",
                "-1001188284602",
                "no_access",
                "No access — reason unknown.",
                conn=self.conn,
                reason_code="channel_private_unknown",
                recheck_required=False,
            )
            acc_rows = list_channel_access(account_id="pg_acc_a", channel_id="1188284602", conn=self.conn)
            self.assertEqual(len(acc_rows), 1)
            self.assertEqual(acc_rows[0].access_status, "no_access")
            self.assertEqual(acc_rows[0].reason_code, "channel_private_unknown")
            self.assertIsNotNone(acc_rows[0].last_checked_at)

            rec = TelegramChannelStateRecord(
                channel_id="-1001188284602",
                status="hidden",
                reason_code="channel_private_unknown",
                reason_detail="No access — reason unknown.",
                consecutive_full_denials=2,
                first_denial_at=now_dt - timedelta(hours=2),
                last_denial_at=now_dt,
                last_confirmed_at=now_dt - timedelta(days=1),
                last_checked_at=now_dt,
                next_retry_at=now_dt + timedelta(hours=1),
                withdrawn_at=None,
                updated_at=now_dt,
            )
            save_channel_access_state(rec, conn=self.conn)
            _MEMORY_CHANNEL_STATES.clear()
            loaded = get_channel_access_state("1188284602", conn=self.conn)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.status, "hidden")
            self.assertEqual(loaded.consecutive_full_denials, 2)
            self.assertEqual(loaded.updated_at, now_dt)

            mark_channel_read_confirmed("-1001188284602", account_id="pg_acc_a", conn=self.conn)
            _MEMORY_CHANNEL_STATES.clear()
            recovered = get_channel_access_state("1188284602", conn=self.conn)
            self.assertIsNotNone(recovered)
            self.assertEqual(recovered.status, "accessible")
            self.assertEqual(recovered.consecutive_full_denials, 0)
            self.assertIsNone(recovered.first_denial_at)
            self.assertIsNone(recovered.next_retry_at)
            self.assertIsNotNone(recovered.last_confirmed_at)


if __name__ == "__main__":
    unittest.main()
