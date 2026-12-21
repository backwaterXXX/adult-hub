"""End-to-end PostgreSQL integration test for Stage 2 multi-account sync resilience.

Verifies on a real disposable PostgreSQL schema using real TelegramAccountRouter,
TelegramProvider.get_history_batch, sync_telegram_channel_pipeline, flush_collected,
and purge_videos / is_cleanup_allowed:
1. Healthy shared channel ingestion commits initial batch + cursor;
2. Losing access on Account A mid-sync seamlessly continues via Account B with
   zero gaps or duplicates in PostgreSQL;
3. Losing access on BOTH accounts does not reset cursors or delete existing DB rows;
4. Recovering access after a pause resumes from watermark/cursor and ingests new
   posts with zero gaps and zero duplicates.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pg_helper import TEST_URL

if TEST_URL:
    os.environ["DATABASE_URL"] = TEST_URL

import pg_helper
from common.managed_sources import canonical_channel_id
from resolver.providers import telegram as tg
from resolver.providers.telegram_account_store import (
    list_channel_access,
    set_channel_access,
    set_memory_only_mode,
    upsert_account,
)
from resolver.providers.telegram_message_cache import _MESSAGE_CACHE
from resolver.providers.telegram_router import get_telegram_router, reset_telegram_router
from sync.provider_registry import is_cleanup_allowed
from sync.sync import flush_collected, purge_videos
from sync.telegram_pipeline import TelegramSyncServices, sync_telegram_channel_pipeline


CHANNEL_ID = "-100777888999"
CANON_CHANNEL = canonical_channel_id(CHANNEL_ID)


class _ChannelPrivateError(Exception):
    pass


_ChannelPrivateError.__name__ = "ChannelPrivateError"


async def _allow_all(account_ids):
    return list(account_ids)


class _DocumentAttributeVideo:
    def __init__(self, duration: int = 600, w: int = 1280, h: int = 720, file_name: str = "") -> None:
        self.duration = duration
        self.w = w
        self.h = h
        self.file_name = file_name


def _make_feed_message(msg_id: int):
    doc = SimpleNamespace(
        id=f"doc_{msg_id}",
        size=10_000_000 + msg_id,
        mime_type="video/mp4",
        attributes=[_DocumentAttributeVideo(duration=600, file_name=f"episode_{msg_id}.mp4", w=1280, h=720)],
        thumbs=[],
    )
    return SimpleNamespace(
        id=msg_id,
        message=f"Episode {msg_id}",
        media=SimpleNamespace(document=doc, alt_documents=[]),
        document=doc,
        photo=None,
        date=None,
    )


class _StatefulChannelClient:
    """Synthetic Telethon client backed by an in-memory shared feed and per-account access toggle."""

    def __init__(self, account_id: str, feed_provider, access_flags: dict[str, bool]) -> None:
        self.account_id = account_id
        self.feed_provider = feed_provider
        self.access_flags = access_flags

    def is_connected(self) -> bool:
        return True

    async def connect(self) -> None:
        return None

    async def get_entity(self, _ref):
        if not self.access_flags.get(self.account_id, True):
            raise _ChannelPrivateError(f"{self.account_id} revoked from {CHANNEL_ID}")
        return SimpleNamespace(id=int(CANON_CHANNEL), title="Shared Multi-Account Channel", restricted=False)

    async def get_messages(self, _entity, limit: int = 50, offset_id: int = 0, ids=None, **_kwargs):
        if not self.access_flags.get(self.account_id, True):
            raise _ChannelPrivateError(f"{self.account_id} revoked during get_messages")
        all_msgs = sorted(self.feed_provider(), key=lambda m: m.id, reverse=True)
        if ids is not None:
            for m in all_msgs:
                if m.id == ids:
                    return m
            return None
        if offset_id:
            all_msgs = [m for m in all_msgs if m.id < offset_id]
        return all_msgs[:limit]


class Stage2PostgresMultiAccountTests(pg_helper.PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        set_memory_only_mode(False)
        self.addCleanup(set_memory_only_mode, False)
        _MESSAGE_CACHE.clear()
        self.tmp = Path(tempfile.mkdtemp(prefix="stage2-pg-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.media_dir = Path(tempfile.mkdtemp(prefix="stage2-media-"))
        self.addCleanup(lambda: shutil.rmtree(self.media_dir, ignore_errors=True))

        for aid in ("acc_a", "acc_b"):
            p = self.tmp / f"{aid}.session"
            p.write_bytes(b"synthetic-session")
            upsert_account(aid, label=aid, session_file=str(p), enabled=True)
            set_channel_access(aid, CHANNEL_ID, "accessible")

        self.feed_ids = [1, 2, 3, 4, 5, 6]
        self.access_flags = {"acc_a": True, "acc_b": True}

        self.loop = asyncio.new_event_loop()
        self.addCleanup(self.loop.close)
        self.loop.run_until_complete(reset_telegram_router())
        self.addCleanup(lambda: self.loop.run_until_complete(reset_telegram_router()))

        auth_patch = patch("resolver.providers.telegram_router.authorized_account_ids", _allow_all)
        auth_patch.start()
        self.addCleanup(auth_patch.stop)

    def _wire_provider(self) -> tg.TelegramProvider:
        router = get_telegram_router()
        router._client_factory = lambda path, *_a: _StatefulChannelClient(
            "acc_a" if path.endswith("acc_a.session") else "acc_b",
            lambda: [_make_feed_message(mid) for mid in self.feed_ids],
            self.access_flags,
        )
        return tg.TelegramProvider()

    def _make_services(self, prov: tg.TelegramProvider) -> TelegramSyncServices:
        def fetch_via_provider(url: str, **kwargs):
            # Call real TelegramProvider.get_history_batch (failover + router + DB store).
            offset_id = None
            limit = 100
            if "?" in url:
                qs = url.split("?", 1)[1]
                for part in qs.split("&"):
                    k, _, v = part.partition("=")
                    if k == "offset_id":
                        offset_id = int(v)
                    elif k == "limit":
                        limit = int(v)
            prov.invalidate_caches()
            return self.loop.run_until_complete(
                prov.get_history_batch(CHANNEL_ID, offset_id=offset_id, limit=limit)
            )

        return TelegramSyncServices(
            resolver_public_url="http://resolver.local",
            resolver_api_url="http://resolver.local",
            map_category=lambda x: None,
            merge_video_fields=lambda *x: None,
            purge_videos=purge_videos,
            fetch_json_with_retry=fetch_via_provider,
            flush_collected=flush_collected,
            logger=logging.getLogger("test_stage2_pg"),
        )

    def _video_ids(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT id FROM videos WHERE provider = 'telegram' ORDER BY id"
        ).fetchall()
        return [r[0] for r in rows]

    def _channel_state(self):
        return self.conn.execute(
            """SELECT backfill_in_progress, backfill_cursor, latest_watermark, latest_cursor
               FROM telegram_channel_state WHERE channel_id = %s""",
            (CHANNEL_ID,),
        ).fetchone()

    def test_shared_channel_single_loss_dual_loss_and_recovery_without_gaps(self) -> None:
        prov = self._wire_provider()
        services = self._make_services(prov)
        cfg = SimpleNamespace(
            studio="Shared Studio",
            title="Shared Multi-Account Channel",
            min_duration_seconds=60,
            max_pages=1,
            history_batch_size=3,
            tags_whitelist=[],
            tags_blacklist=[],
        )

        with patch("resolver.providers.telegram.is_channel_authorized", return_value=True), \
             patch("resolver.providers.telegram._get_config", return_value=None):
            # Phase 1: Initial backfill batch (messages 6, 5 -> backfill_cursor=5, in_progress=1).
            cfg.history_batch_size = 2
            res1 = sync_telegram_channel_pipeline(
                CHANNEL_ID, cfg, self.conn, self.media_dir, {}, services=services, sync_mode="backfill"
            )
            self.assertEqual(res1.warnings, [])
            state1 = self._channel_state()
            self.assertEqual(state1[0], 1)   # backfill_in_progress == 1
            self.assertEqual(state1[1], 5)   # backfill_cursor == 5
            self.assertEqual(self._video_ids(), [
                f"telegram:{CHANNEL_ID}:5:doc_5",
                f"telegram:{CHANNEL_ID}:6:doc_6",
            ])

            # Phase 2: Account A loses channel access mid-backfill -> fails over seamlessly to Account B!
            self.access_flags["acc_a"] = False
            res2 = sync_telegram_channel_pipeline(
                CHANNEL_ID, cfg, self.conn, self.media_dir, {}, services=services, sync_mode="backfill"
            )
            self.assertEqual(res2.warnings, [])
            access_rows = {r.account_id: r.access_status for r in list_channel_access(channel_id=CHANNEL_ID)}
            self.assertEqual(access_rows["acc_a"], "no_access")
            self.assertEqual(access_rows["acc_b"], "accessible")
            state2 = self._channel_state()
            self.assertEqual(state2[1], 3)   # backfill_cursor == 3

            # Finish final backfill batch (2, 1) and ingest new posts (7, 8) via surviving Account B.
            res2b = sync_telegram_channel_pipeline(
                CHANNEL_ID, cfg, self.conn, self.media_dir, {}, services=services, sync_mode="backfill"
            )
            self.assertEqual(res2b.warnings, [])
            self.feed_ids.extend([7, 8])
            res2c = sync_telegram_channel_pipeline(
                CHANNEL_ID, cfg, self.conn, self.media_dir, {}, services=services, sync_mode="scheduled"
            )
            self.assertEqual(res2c.warnings, [])
            ids_after_failover = self._video_ids()
            self.assertEqual(
                ids_after_failover,
                sorted(f"telegram:{CHANNEL_ID}:{mid}:doc_{mid}" for mid in range(1, 9)),
            )

            # Phase 3: Both accounts lose access; new sync fails and MUST NOT delete DB entries or cursors.
            self.access_flags["acc_b"] = False
            self.feed_ids.extend([9, 10])
            providers_succeeded: set[str] = set()
            with self.assertRaises(RuntimeError):
                sync_telegram_channel_pipeline(
                    CHANNEL_ID, cfg, self.conn, self.media_dir, {}, services=services, sync_mode="scheduled"
                )
            self.assertFalse(is_cleanup_allowed(f"telegram:{CHANNEL_ID}:5:doc_5", "telegram", providers_succeeded))
            removed = purge_videos(
                self.conn,
                self.media_dir,
                [f"telegram:{CHANNEL_ID}:5:doc_5"],
                "dual account outage check",
                providers_succeeded=providers_succeeded,
            )
            self.assertEqual(removed, 0)
            self.assertEqual(self._video_ids(), ids_after_failover)
            state_outage = self._channel_state()
            self.assertEqual(state_outage[2], 8)  # watermark intact

            # Phase 4: Pause ends and both accounts regain access -> ingests 9, 10 cleanly with 0 gaps/dupes.
            self.access_flags["acc_a"] = True
            self.access_flags["acc_b"] = True
            set_channel_access("acc_a", CHANNEL_ID, "accessible")
            set_channel_access("acc_b", CHANNEL_ID, "accessible")
            router = get_telegram_router()
            router._channel_failures.clear()

            res4 = sync_telegram_channel_pipeline(
                CHANNEL_ID, cfg, self.conn, self.media_dir, {}, services=services, sync_mode="scheduled"
            )
            self.assertEqual(res4.warnings, [])
            final_ids = self._video_ids()
            expected_ids = sorted(f"telegram:{CHANNEL_ID}:{mid}:doc_{mid}" for mid in range(1, 11))
            self.assertEqual(final_ids, expected_ids)


if __name__ == "__main__":
    unittest.main()
