import errno
from datetime import datetime, timezone
import logging
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

try:
    import telethon  # noqa: F401
except ImportError:
    telethon_mock = MagicMock()
    sys.modules["telethon"] = telethon_mock
    sys.modules["telethon.tl"] = telethon_mock.tl
    sys.modules["telethon.tl.functions"] = telethon_mock.tl.functions
    sys.modules["telethon.tl.types"] = telethon_mock.tl.types
    sys.modules["telethon.errors"] = telethon_mock.errors

try:
    import numpy  # noqa: F401
except ImportError:
    sys.modules["numpy"] = MagicMock()

from fastapi import HTTPException, Request
from fastapi.responses import Response

from common.telegram_access_guard import (
    TelegramAccessDeferred,
    assert_telegram_channel_read_allowed,
)
from resolver.providers.telegram_retry import retry_delay
from resolver.providers.telegram_router import TelegramAccountRouter
from sync.http_client import SyncStopRequested, fetch_json_with_retry
from sync.telegram_pipeline import _ChannelSync
from tests.test_resolver_http import Provider, ResolverHarness


class AccessConnection:
    def __init__(self, row=None, error=None):
        self.row = row
        self.error = error
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((sql, params))
        if self.error is not None:
            raise self.error
        key = params[0]
        if isinstance(key, (list, tuple, set)):
            rows = [self.row(item) for item in key] if callable(self.row) else [self.row]
            rows = [row for row in rows if row]
            return SimpleNamespace(
                fetchone=lambda: rows[0] if rows else None,
                fetchall=lambda: rows,
            )
        row = self.row(key) if callable(self.row) else self.row
        return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [row] if row else [])


def access_row(status="accessible", reason="", retry_at=None):
    return status, reason, "detail", retry_at, None


class TelegramAccessGuardTests(unittest.TestCase):
    def test_alias_withdrawn_and_alternate_source_state(self):
        def row(channel):
            if channel == "123":
                return access_row("withdrawn", "channel_restricted")
            return access_row("accessible")

        conn = AccessConnection(row)
        with self.assertRaises(TelegramAccessDeferred) as raised:
            assert_telegram_channel_read_allowed(conn, "-100123", now=1000)
        self.assertEqual(raised.exception.status, "withdrawn")
        assert_telegram_channel_read_allowed(conn, "-100222", now=1000)
        self.assertEqual(
            [call[1][0] for call in conn.calls],
            [["-100123", "123"], ["-100222", "222"]],
        )

    def test_numeric_alias_checks_the_stored_prefix_form(self):
        conn = AccessConnection(
            lambda channel: access_row("withdrawn", "channel_restricted")
            if channel == "-100123" else None,
        )
        with self.assertRaises(TelegramAccessDeferred):
            assert_telegram_channel_read_allowed(conn, "-100123", now=1000)
        canonical_conn = AccessConnection(
            lambda channel: access_row("withdrawn", "channel_restricted")
            if channel == "123" else None,
        )
        with self.assertRaises(TelegramAccessDeferred):
            assert_telegram_channel_read_allowed(canonical_conn, "-123", now=1000)

    def test_username_alias_uses_the_most_restrictive_row(self):
        def row(channel):
            if channel == "name":
                return access_row("withdrawn", "channel_restricted")
            return access_row("accessible")

        conn = AccessConnection(row)
        with self.assertRaises(TelegramAccessDeferred):
            assert_telegram_channel_read_allowed(conn, "@name", now=1000)
        self.assertTrue(any("ANY(%s)" in call[0] for call in conn.calls))
        assert_telegram_channel_read_allowed(
            AccessConnection(lambda _channel: access_row("accessible")), "name", now=1000,
        )

    def test_retry_window_and_disabled_config_block_before_io(self):
        retry_at = datetime.fromtimestamp(1100, tz=timezone.utc)
        conn = AccessConnection(access_row("accessible", "flood_wait", retry_at))
        with self.assertRaises(TelegramAccessDeferred) as raised:
            assert_telegram_channel_read_allowed(conn, "123", now=1000)
        self.assertEqual(raised.exception.retry_after, 100)
        assert_telegram_channel_read_allowed(conn, "123", now=1100)
        with self.assertRaises(TelegramAccessDeferred) as invalid:
            assert_telegram_channel_read_allowed(
                AccessConnection(access_row("accessible", "", "not-a-timestamp")),
                "123", now=1000,
            )
        self.assertEqual(invalid.exception.reason_code, "invalid_retry_window")

        config = SimpleNamespace(is_telegram_channel_enabled=lambda _channel: False)
        with self.assertRaises(TelegramAccessDeferred) as disabled:
            assert_telegram_channel_read_allowed(AccessConnection(), "123", config=config, now=1000)
        self.assertEqual(disabled.exception.status, "disabled")
        with self.assertRaises(TelegramAccessDeferred) as disabled_row:
            assert_telegram_channel_read_allowed(
                AccessConnection(access_row("disabled", "source_disabled")), "123", now=1000,
            )
        self.assertEqual(disabled_row.exception.status, "disabled")
        self.assertEqual(disabled_row.exception.reason_code, "source_disabled")

    def test_state_read_error_is_not_permission_to_download(self):
        with self.assertRaisesRegex(RuntimeError, "database unavailable"):
            assert_telegram_channel_read_allowed(AccessConnection(error=RuntimeError("database unavailable")), "123")

    def test_pre_sync_state_error_fails_closed(self):
        from sync.sync_orchestration import _should_skip_channel_before_sync

        sp = SimpleNamespace(conn=MagicMock(), source_warnings={}, source_error_details={})
        with patch("sync.sync_orchestration._channel_access_row", side_effect=RuntimeError("down")):
            self.assertTrue(_should_skip_channel_before_sync(sp, SimpleNamespace(id="-100123")))
        self.assertEqual(sp.source_warnings["telegram:-100123"], ["access_state_unavailable"])

    def test_pre_sync_disabled_state_is_not_allowed(self):
        from sync.sync_orchestration import _should_skip_channel_before_sync

        sp = SimpleNamespace(conn=MagicMock(), source_warnings={}, source_error_details={})
        with patch(
            "sync.sync_orchestration._channel_access_row",
            return_value=access_row("disabled", "source_disabled"),
        ), patch("sync.sync_orchestration._enqueue_unconfirmed_backup_checks"):
            self.assertTrue(_should_skip_channel_before_sync(sp, SimpleNamespace(id="-100123")))
        self.assertEqual(
            sp.source_warnings["telegram:-100123"], ["disabled:source_disabled"],
        )


class PipelineAccessGuardTests(unittest.TestCase):
    def channel(self, fetch, guard):
        channel = _ChannelSync.__new__(_ChannelSync)
        channel.channel_id = "-100123"
        channel.services = SimpleNamespace(
            resolver_api_url="http://resolver",
            fetch_json_with_retry=fetch,
            check_channel_access=guard,
            stop_requested=None,
            observe_stage=None,
            logger=logging.getLogger("test-sync-resource"),
        )
        channel.conn = MagicMock()
        channel.cursor = 90
        channel.batch_size = 100
        channel.resumable_warnings = []
        channel.failures = []
        channel.monotonic = time.monotonic
        return channel

    def run_with_guard(self, guard):
        http_calls = []

        def fetch(*args, **kwargs):
            kwargs["before_attempt"]()
            http_calls.append(args[0])
            return {}

        channel = self.channel(fetch, guard)
        channel._load_channel_state = MagicMock()
        channel.sync_mode = "new"
        channel.backfill = 0
        channel.watermark = 1
        channel.max_pages = 1
        channel.latest_cursor = None
        channel.latest_head = None
        channel.head_has_videos = None
        channel.collected = {}
        channel.synced_ids = set()
        channel.deferred = False
        channel.filter_changed = False
        channel._persist_collected = MagicMock()
        channel._apply_filter_outcome = MagicMock()
        result = channel.run()
        return channel, result, http_calls

    def test_run_treats_mid_channel_withdrawal_as_resumable_not_failure(self):
        def withdrawn(_channel):
            raise TelegramAccessDeferred("withdrawn", "channel_restricted")

        channel, result, http_calls = self.run_with_guard(withdrawn)
        self.assertEqual(http_calls, [])
        self.assertEqual(channel.failures, [])
        self.assertEqual(channel.cursor, 90)
        self.assertIn("deferred", result.warnings[0])
        channel._persist_collected.assert_not_called()
        channel._apply_filter_outcome.assert_not_called()

    def test_latest_page_defer_is_observed_without_counting_a_failure(self):
        http_calls = []

        def withdrawn(_channel):
            raise TelegramAccessDeferred("withdrawn", "channel_restricted")

        def fetch(*args, **kwargs):
            kwargs["before_attempt"]()
            http_calls.append(args[0])
            return {}

        channel = self.channel(fetch, withdrawn)
        observations = []
        channel.services.observe_stage = (
            lambda name, elapsed, failed=False, *, deferred=False:
            observations.append((name, elapsed, failed, deferred))
        )
        channel.latest_cursor = None
        channel.collected = {}
        channel.deferred = False

        self.assertTrue(channel._scan_latest_page(1))

        self.assertEqual(http_calls, [])
        self.assertEqual(channel.failures, [])
        self.assertEqual(len(observations), 1)
        name, elapsed, failed, deferred = observations[0]
        self.assertEqual(name, "telegram_category_fetch")
        self.assertGreaterEqual(elapsed, 0)
        self.assertFalse(failed)
        self.assertTrue(deferred)

    def test_deferred_stage_metric_has_a_separate_counter(self):
        from sync.sync_metrics import observe_sync_stage

        metrics = {"stages": {}}
        observe_sync_stage(metrics, "telegram_category_fetch", 0.25, deferred=True)
        self.assertEqual(metrics["stages"]["telegram_category_fetch"], {
            "calls": 1,
            "failures": 0,
            "deferred": 1,
            "total_seconds": 0.25,
            "max_seconds": 0.25,
        })

    def test_run_treats_stop_as_interrupted_not_source_failure(self):
        def stopped(_channel):
            raise SyncStopRequested("stop requested")

        channel, result, http_calls = self.run_with_guard(stopped)
        self.assertEqual(http_calls, [])
        self.assertEqual(channel.failures, [])
        self.assertIn("interrupted", result.warnings[0])
        channel._persist_collected.assert_not_called()
        channel._apply_filter_outcome.assert_not_called()

    def test_withdrawal_before_history_fetch_preserves_cursor_and_retention_gate(self):
        http_calls = []

        def guard(_channel):
            raise TelegramAccessDeferred("withdrawn", "channel_restricted")

        def fetch(*args, **kwargs):
            kwargs["before_attempt"]()
            http_calls.append(args[0])
            return {}

        channel = self.channel(fetch, guard)
        observations = []
        channel.services.observe_stage = (
            lambda name, elapsed, failed=False, *, deferred=False:
            observations.append((name, failed, deferred))
        )
        channel._run_history_batch()
        self.assertEqual(http_calls, [])
        self.assertEqual(channel.cursor, 90)
        self.assertEqual(len(channel.resumable_warnings), 1)
        self.assertEqual(observations, [("telegram_history_fetch", False, True)])
        channel.conn.execute.assert_not_called()
        channel.conn.rollback.assert_called_once_with()

    def test_history_access_database_error_rolls_back_the_shared_connection(self):
        http_calls = []

        def guard(_channel):
            raise RuntimeError("database unavailable")

        def fetch(*args, **kwargs):
            kwargs["before_attempt"]()
            http_calls.append(args[0])
            return {}

        channel = self.channel(fetch, guard)
        channel._run_history_batch()

        self.assertEqual(http_calls, [])
        self.assertEqual(channel.cursor, 90)
        self.assertEqual(channel.failures, [])
        self.assertIn("history batch:", channel.resumable_warnings[0])
        channel.conn.rollback.assert_called_once_with()
        channel.conn.execute.assert_not_called()

    def test_empty_page_cannot_reset_cursor_when_has_more_is_true(self):
        def fetch(*_args, **_kwargs):
            return {"videos": [], "message_count": 0, "has_more": True, "next_offset_id": None}

        channel = self.channel(fetch, None)
        channel._collect = MagicMock(return_value=(0, []))
        channel._persist_collected = MagicMock()
        channel._run_history_batch()
        self.assertEqual(channel.cursor, 90)
        self.assertIn("cursor did not advance", channel.failures[0])
        channel.conn.execute.assert_not_called()
        channel.conn.rollback.assert_called_once_with()

    def test_empty_page_with_a_cursor_cannot_collect_persist_or_advance(self):
        def fetch(*_args, **_kwargs):
            return {"videos": [{"id": "unconfirmed"}], "message_count": 0,
                    "has_more": True, "next_offset_id": 80}

        channel = self.channel(fetch, None)
        channel._collect = MagicMock(return_value=(1, ["telegram:-100123:1"]))
        channel._persist_collected = MagicMock()
        channel._run_history_batch()
        self.assertEqual(channel.cursor, 90)
        channel._collect.assert_not_called()
        channel._persist_collected.assert_not_called()
        channel.conn.execute.assert_not_called()
        self.assertIn("cursor did not advance", channel.failures[0])

    def test_empty_latest_page_with_more_cannot_complete_the_scan(self):
        def fetch(*_args, **_kwargs):
            return {"videos": [], "message_count": 0, "has_more": True,
                    "next_offset_id": 80, "highest_id": 100}

        channel = self.channel(fetch, None)
        channel.latest_cursor = None
        channel.latest_head = None
        channel.watermark = 100
        channel._collect = MagicMock(return_value=(0, []))
        channel.services.flush_collected = MagicMock()
        self.assertTrue(channel._scan_latest_page(1))
        self.assertIsNone(channel.latest_cursor)
        self.assertIsNone(channel.latest_head)
        channel._collect.assert_not_called()
        channel.services.flush_collected.assert_not_called()
        channel.conn.execute.assert_not_called()
        self.assertIn("cursor did not advance", channel.failures[0])


class HttpRetrySafetyTests(unittest.TestCase):
    def test_guard_runs_before_every_retry_and_blocks_second_download(self):
        guard_calls = []
        http_calls = []

        def guard():
            guard_calls.append(1)
            if len(guard_calls) == 2:
                raise TelegramAccessDeferred("withdrawn", "channel_restricted")

        def get(_url, *, timeout):
            http_calls.append(timeout)
            raise OSError(errno.ECONNRESET, "first attempt")

        with self.assertRaises(TelegramAccessDeferred):
            fetch_json_with_retry(
                "http://resolver.invalid/history", http_get_fn=get, logger=MagicMock(),
                sleep_fn=lambda _delay: None, before_attempt=guard,
                random_fn=lambda _a, _b: 0.0,
            )
        self.assertEqual(len(guard_calls), 2)
        self.assertEqual(len(http_calls), 1)

    def test_production_fetch_marks_guard_and_stop_as_deferred_not_http_failure(self):
        import sync.sync as sync_facade

        for error in (
            TelegramAccessDeferred("withdrawn", "channel_restricted"),
            SyncStopRequested("stop requested"),
        ):
            with self.subTest(error=type(error).__name__):
                metrics = {
                    "stages": {},
                    "http": {"failed_attempts": 0, "retries": 0, "rate_limited": 0},
                    "http_hosts": {},
                }

                def guard(error=error):
                    raise error

                with patch.object(sync_facade, "_ACTIVE_SYNC_METRICS", metrics), \
                     patch.object(sync_facade, "stop_requested", return_value=False), \
                     patch.object(sync_facade, "http_get") as http_get:
                    with self.assertRaises(type(error)):
                        sync_facade.fetch_json_with_retry(
                            "http://resolver.invalid/history", before_attempt=guard,
                        )

                http_get.assert_not_called()
                self.assertEqual(metrics["http"], {
                    "failed_attempts": 0, "retries": 0, "rate_limited": 0,
                })
                self.assertEqual(metrics["http_hosts"], {})
                stage = metrics["stages"]["http_request"]
                self.assertEqual(stage["calls"], 1)
                self.assertEqual(stage["failures"], 0)
                self.assertEqual(stage["deferred"], 1)

    def test_production_fetch_keeps_historical_per_attempt_backoff_defaults(self):
        import sync.sync as sync_facade

        config = SimpleNamespace(sync=SimpleNamespace(
            retry_backoff_base_seconds=30,
            retry_backoff_max_seconds=1800,
        ))
        with patch.object(sync_facade, "CONFIG", config), \
             patch.object(sync_facade, "_ACTIVE_SYNC_METRICS", None), \
             patch.object(sync_facade, "_fetch_json_with_retry", return_value={"ok": True}) as fetch:
            result = sync_facade.fetch_json_with_retry("http://resolver.invalid/history")

        self.assertEqual(result, {"ok": True})
        kwargs = fetch.call_args.kwargs
        self.assertEqual(kwargs["backoff_base_seconds"], 3.0)
        self.assertEqual(kwargs["backoff_max_seconds"], 30.0)

    def test_full_retry_after_is_not_capped_or_jittered(self):
        error = RuntimeError("429 Too Many Requests")
        error.response = SimpleNamespace(headers={"Retry-After": "120"})
        calls = []
        sleeps = []

        def get(_url, *, timeout):
            calls.append(timeout)
            if len(calls) == 1:
                raise error
            return b'{"ok": true}'

        def no_jitter(_a, _b):
            raise AssertionError("server wait must not be jittered")

        result = fetch_json_with_retry(
            "http://resolver.invalid/history", http_get_fn=get, logger=MagicMock(),
            sleep_fn=sleeps.append, random_fn=no_jitter,
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(sleeps, [120.0])

    def test_transient_backoff_uses_controlled_jitter_and_cap(self):
        calls = []
        sleeps = []
        bounds = []

        def get(_url, *, timeout):
            calls.append(timeout)
            if len(calls) == 1:
                raise OSError(errno.ECONNRESET, "temporary")
            return b'{"ok": true}'

        def random_fn(low, high):
            bounds.append((low, high))
            return 0.5

        fetch_json_with_retry(
            "http://resolver.invalid/history", http_get_fn=get, logger=MagicMock(),
            sleep_fn=sleeps.append, random_fn=random_fn,
            backoff_base_seconds=10, backoff_max_seconds=100,
        )
        self.assertEqual(bounds, [(-2.0, 2.0)])
        self.assertEqual(sleeps, [10.5])

    def test_stop_interrupts_retry_backoff(self):
        stopped = False
        sleeps = []

        def get(_url, *, timeout):
            nonlocal stopped
            stopped = True
            raise OSError(errno.ECONNRESET, "temporary")

        with self.assertRaises(SyncStopRequested):
            fetch_json_with_retry(
                "http://resolver.invalid/history", http_get_fn=get, logger=MagicMock(),
                sleep_fn=sleeps.append, should_stop=lambda: stopped,
            )
        self.assertEqual(sleeps, [])


class RunnerBackoffTests(unittest.TestCase):
    def test_daemon_backoff_jitter_is_capped(self):
        import sync.runner as runner

        with patch.object(runner, "BASE_BACKOFF_SECONDS", 30), \
             patch.object(runner, "MAX_BACKOFF_SECONDS", 90), \
             patch.object(runner, "consecutive_errors", 3), \
             patch.object(runner.random, "uniform", return_value=18.0) as random_fn, \
             patch.object(runner, "wait_with_trigger", return_value=False) as wait, \
             patch.object(runner, "LOGGER", MagicMock()):
            runner._wait_after_failure(False)
        random_fn.assert_called_once_with(-18.0, 18.0)
        wait.assert_called_once_with(90.0, allow_schedule=False)


class TelegramRetrySafetyTests(unittest.TestCase):
    def test_non_flood_jitter_is_bounded_and_flood_wait_is_full(self):
        self.assertEqual(retry_delay(ConnectionResetError(), 2, random_fn=lambda _a, _b: 0.1), 1.1)
        flood = SimpleNamespace(seconds=120)
        self.assertEqual(retry_delay(flood, 1, random_fn=lambda _a, _b: (_ for _ in ()).throw(AssertionError())), 120)

    def test_router_honors_full_flood_cooldown(self):
        now = [1000.0]
        router = TelegramAccountRouter(clock=lambda: now[0])
        router.record_flood_wait("acc1", 120)
        now[0] += 119
        self.assertTrue(router.is_account_cooling_down("acc1"))
        self.assertEqual(router.get_cooldown_remaining("acc1"), 1)
        now[0] += 1
        self.assertFalse(router.is_account_cooling_down("acc1"))


class BackgroundRouteTests(ResolverHarness):
    def load_route(self, candidate_fn):
        module = self.load()
        provider = Provider(stream="tg://-1001:42")
        self.use_providers(module, telegram=provider)
        self.use_cache(module)
        module._get_stream_candidate_ids = candidate_fn

        async def background_allowed(candidate):
            return candidate in candidate_fn(candidate)

        module._background_candidate_allowed = background_allowed
        self.stack.enter_context(patch.object(module.transfer_priority, "playback_active", return_value=False))
        module.record_usage_event = lambda *_args, **_kwargs: None
        module.record_playback_attempt = lambda *_args, **_kwargs: None
        module.record_stream_usage = lambda *_args, **_kwargs: None

        async def proxy(_request, _url, _cache_key=None):
            return Response(content=b"ok")

        module.proxy_fetch_response = proxy
        return module, provider

    @staticmethod
    def request():
        return Request({"type": "http", "method": "GET", "client": ("testclient", 123), "headers": []})

    def test_withdrawn_primary_is_not_resolved_but_alternate_is_used(self):
        primary = "telegram:primary"
        backup = "telegram:backup"
        calls = []

        def candidates(video_id):
            calls.append(video_id)
            if len(calls) == 1:
                return [primary, backup]
            if video_id == primary:
                return []
            return [video_id]

        module, provider = self.load_route(candidates)
        response = self.complete(module.play_stream(self.request(), primary, "proxy", None, None, "background"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(provider.resolved, ["backup"])
        self.assertNotIn("primary", provider.resolved)

    def test_no_available_background_source_defers_without_provider_io(self):
        module, provider = self.load_route(lambda _video_id: [])
        with self.assertRaises(HTTPException) as raised:
            self.complete(module.play_stream(self.request(), "telegram:primary", "proxy", None, None, "background"))
        self.assertEqual(raised.exception.status_code, 425)
        self.assertEqual(raised.exception.headers["X-Adult-Hub-Deferred"], "source_unavailable")
        self.assertEqual(provider.resolved, [])

    def test_background_filter_honors_disabled_yaml_channel(self):
        module = self.load()
        conn = AccessConnection(access_row("accessible"))
        disabled = SimpleNamespace(is_telegram_channel_enabled=lambda _channel: False)
        with patch.object(module, "app_config", disabled):
            self.assertEqual(
                module._filter_background_candidates(conn, ["telegram:-1001:42"]), [],
            )
        self.assertEqual(conn.calls, [])

    def test_direct_background_recheck_honors_withdrawal_and_deactivation(self):
        module = self.load()
        enabled = SimpleNamespace(is_telegram_channel_enabled=lambda _channel: True)
        withdrawn = MagicMock()
        withdrawn.execute.return_value.fetchall.return_value = [
            access_row("withdrawn", "channel_restricted"),
        ]
        with patch.object(module, "app_config", enabled), \
             patch.object(module, "_playback_db_connect", return_value=withdrawn):
            self.assertFalse(self.complete(module._real_background_candidate_allowed("telegram:-1001:42")))
        withdrawn.close.assert_called_once_with()

        deactivated = MagicMock()
        deactivated.execute.side_effect = [
            SimpleNamespace(fetchone=lambda: access_row("accessible")),
            SimpleNamespace(fetchone=lambda: (0,)),
        ]
        with patch.object(module, "app_config", enabled), \
             patch.object(module, "_playback_db_connect", return_value=deactivated):
            self.assertFalse(self.complete(module._real_background_candidate_allowed("telegram:-1001:42")))
        deactivated.close.assert_called_once_with()

    def test_manual_playback_does_not_use_background_recheck(self):
        calls = []

        def candidates(video_id):
            calls.append(video_id)
            return [video_id]

        module, provider = self.load_route(candidates)
        response = self.complete(module.play_stream(self.request(), "telegram:primary", "proxy", None, None, "playback"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, ["telegram:primary"])
        self.assertEqual(provider.resolved, ["primary"])

    def test_background_head_size_probe_blocks_withdrawn_source_before_telegram(self):
        from common import transfer_priority
        from sync.video_fingerprints import FingerprintBudget

        module, provider = self.load_route(lambda _video_id: [])
        request = Request({
            "type": "http",
            "method": "HEAD",
            "client": ("127.0.0.1", 123),
            "headers": [
                (b"user-agent", b"python-httpx/0.27.0"),
                *[
                    (k.lower().encode("ascii"), v.encode("ascii"))
                    for k, v in transfer_priority.background_request_headers("phash").items()
                ],
            ],
        })
        with self.assertRaises(HTTPException) as raised:
            self.complete(module.play_stream(request, "telegram:primary", "proxy", None, None, None))
        self.assertEqual(raised.exception.status_code, 425)
        self.assertEqual(raised.exception.headers["X-Adult-Hub-Deferred"], "source_unavailable")
        self.assertEqual(provider.resolved, [])

        # Manual HEAD (no background marker/usage) remains unblocked.
        module2, provider2 = self.load_route(lambda video_id: [video_id])
        manual_head = Request({
            "type": "http",
            "method": "HEAD",
            "client": ("203.0.113.10", 123),
            "headers": [(b"user-agent", b"ExoPlayer/2.19")],
        })
        resp = self.complete(module2.play_stream(manual_head, "telegram:primary", "proxy", None, None, None))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(provider2.resolved, ["primary"])

        # FingerprintBudget.load_size() must send background headers and handle 425 source_unavailable.
        captured = []

        class HeadResponse:
            status_code = 425
            headers = {"x-adult-hub-deferred": "source_unavailable"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def raise_for_status(self):
                raise AssertionError("425 source_unavailable must raise SourceUnavailableDeferred before raise_for_status")

        class FakeClient:
            def stream(self, method, url, *, headers=None, timeout=None):
                captured.append((method, url, dict(headers or {}), timeout))
                return HeadResponse()

        budget = FingerprintBudget("telegram:-1001:42:u", budget=4096)
        budget.http_client = FakeClient()
        with patch.object(transfer_priority, "priority_enabled", return_value=False):
            with self.assertRaises(transfer_priority.SourceUnavailableDeferred):
                budget.load_size()
        self.assertEqual(captured[0][0], "HEAD")
        self.assertEqual(captured[0][2].get("X-Adult-Hub-Transfer"), "phash")

    def test_background_variants_and_thumb_block_withdrawn_source(self):
        from common import transfer_priority
        from common.video_variants import fetch_and_select_best_variant_with_meta
        import resolver.catalog_api as catalog_api

        # Variants endpoint blocks background query when source is unavailable, while manual stays untouched.
        module, provider = self.load_route(lambda _video_id: [])
        provider.get_video_variants = MagicMock(return_value={"status": "ready", "has_alternatives": False, "variants": []})
        bg_req = Request({
            "type": "http",
            "method": "GET",
            "client": ("127.0.0.1", 123),
            "headers": [],
        })
        with self.assertRaises(HTTPException) as raised:
            self.complete(module.get_video_variants(bg_req, "telegram:primary", usage="background"))
        self.assertEqual(raised.exception.status_code, 425)
        self.assertEqual(raised.exception.headers["X-Adult-Hub-Deferred"], "source_unavailable")
        provider.get_video_variants.assert_not_called()

        # fetch_and_select_best_variant_with_meta sends usage=background.
        seen_urls = []

        class VariantClient:
            def get(self, url, timeout=None):
                seen_urls.append(url)
                return SimpleNamespace(status_code=425, json=lambda: {})

        best_id, orig_size = fetch_and_select_best_variant_with_meta(
            "http://resolver:8090/admin", "telegram:primary", http_client=VariantClient(),
        )
        self.assertIsNone(best_id)
        self.assertIsNone(orig_size)
        self.assertIn("usage=background", seen_urls[0])

        # /api/thumb blocks explicit background request on withdrawn channel without touching provider.
        thumb_provider = MagicMock()
        thumb_provider.is_channel_authorized.return_value = True
        thumb_req = Request({
            "type": "http",
            "method": "GET",
            "client": ("127.0.0.1", 123),
            "headers": [
                (b"user-agent", b"python-httpx/0.27.0"),
                *[
                    (k.lower().encode("ascii"), v.encode("ascii"))
                    for k, v in transfer_priority.background_request_headers("thumbnail").items()
                ],
            ],
        })
        with patch.object(catalog_api, "get_provider", return_value=thumb_provider), \
             patch.object(catalog_api, "_local_artwork_response", return_value=None), \
             patch("resolver.app._background_candidate_allowed", return_value=False):
            with self.assertRaises(HTTPException) as thumb_raised:
                self.complete(catalog_api.api_thumb(thumb_req, provider="telegram", ref="-1001:42:u"))
        self.assertEqual(thumb_raised.exception.status_code, 425)
        self.assertEqual(thumb_raised.exception.headers["X-Adult-Hub-Deferred"], "source_unavailable")
        thumb_provider.download_thumb.assert_not_called()


class SourceUnavailableDeferralTests(unittest.TestCase):
    def test_source_unavailable_425_does_not_trigger_playback_deferred_loops(self):
        from common import transfer_priority
        from sync import scene_scraper_fingerprint_backfill as backfill
        from sync import scene_scraper_oshash as oshash
        from sync.video_fingerprints import FingerprintBudget

        headers = {"X-Adult-Hub-Deferred": "source_unavailable"}
        self.assertFalse(transfer_priority.is_deferred_response(425, headers))
        self.assertEqual(transfer_priority.deferred_reason(425, headers), "source_unavailable")

        # FingerprintBudget._stream_block raises SourceUnavailableDeferred and refunds reservation.
        class BlockResp:
            status_code = 425
            headers = {"x-adult-hub-deferred": "source_unavailable"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def iter_bytes(self):
                return iter(())

        class BlockClient:
            def stream(self, *_args, **_kwargs):
                return BlockResp()

        budget = FingerprintBudget("telegram:-1001:42:u", budget=4096)
        budget.total_size = 8192
        budget.http_client = BlockClient()
        with patch.object(transfer_priority, "priority_enabled", return_value=False), \
             patch("sync.video_fingerprints.reserve_telegram_fingerprint_bytes"), \
             patch("sync.video_fingerprints.refund_telegram_fingerprint_bytes") as refund:
            with self.assertRaises(transfer_priority.SourceUnavailableDeferred):
                budget.fetch(0, 63)
        refund.assert_called_once()

        # generate_telegram_phashes skips the withdrawn video and processes the next healthy video.
        conn = MagicMock()
        calls = []

        def fake_store(_conn, vid, *_args, **_kwargs):
            calls.append(vid)
            if vid == "telegram:-1001:1:a":
                raise transfer_priority.SourceUnavailableDeferred("withdrawn")
            return {"queued": False, "skipped_disabled": True}

        with patch.object(backfill, "_fetch_phash_candidate_rows",
                          return_value=[("telegram:-1001:1:a", 120), ("telegram:-1002:2:b", 120)]), \
             patch.object(backfill, "_store_one_telegram_phash", side_effect=fake_store), \
             patch.object(backfill, "_record_error_attempt") as record_err, \
             patch.object(transfer_priority, "priority_enabled", return_value=False):
            checked, generated = backfill.generate_telegram_phashes(conn, limit=2, sleep_sec=0)
        self.assertEqual(calls, ["telegram:-1001:1:a", "telegram:-1002:2:b"])
        self.assertEqual((checked, generated), (2, 1))
        record_err.assert_called_once()

        # OSHASH reader raises SourceUnavailableDeferred, not PlaybackDeferred.
        reader = oshash._TelegramRangeReader(BlockClient(), "http://resolver/stream", 4096)
        with patch.object(transfer_priority, "priority_enabled", return_value=False), \
             patch.object(oshash, "reserve_telegram_fingerprint_bytes"), \
             patch.object(oshash, "refund_telegram_fingerprint_bytes") as oshash_refund:
            with self.assertRaises(transfer_priority.SourceUnavailableDeferred):
                reader.fetch(0, 63)
        oshash_refund.assert_called_once()

        # artwork_generate distinguishes 425 source_unavailable from playback deferral.
        from sync import duplicate_job_external_handlers as handlers
        probe_resp = SimpleNamespace(status_code=425, headers={"X-Adult-Hub-Deferred": "source_unavailable"})
        with patch("httpx.head", return_value=probe_resp):
            with self.assertRaises(transfer_priority.SourceUnavailableDeferred):
                handlers._raise_artwork_deferral("http://resolver/admin/play/telegram:1:2/stream?usage=probe")

        # republish_pending_videos skips withdrawn telegram items before downloading images.
        import tempfile
        from pathlib import Path
        from sync import video_flush

        with tempfile.TemporaryDirectory() as tmpdir:
            repub_conn = AccessConnection(access_row("withdrawn", "channel_restricted"))
            dl_mock = MagicMock()
            services = SimpleNamespace(
                logger=logging.getLogger("test-repub"),
                download_image=dl_mock,
            )
            prepared = {
                "comp_id": "telegram:-1001:42:u",
                "provider": "telegram",
                "jpg_file": Path(tmpdir) / "test.jpg",
                "thumb_url": "http://resolver/admin/api/thumb?provider=telegram&ref=-1001%3A42%3Au",
            }
            with patch.object(video_flush, "publication_pending_ids", return_value=["telegram:-1001:42:u"]), \
                 patch.object(video_flush, "prepared_from_catalog", return_value=prepared):
                summary = video_flush.republish_pending_videos(repub_conn, Path(tmpdir), services=services)
            self.assertEqual(summary, {"pending": 1, "published": 0, "failed": 0})
            dl_mock.assert_not_called()

    def test_sync_orchestration_respects_numeric_and_invalid_retry_windows(self):
        from sync.sync_orchestration import _recheck_success_access, _should_skip_channel_before_sync

        sp = SimpleNamespace(conn=MagicMock(), source_warnings={}, source_error_details={})
        ch = SimpleNamespace(id="-100123")
        with patch("sync.sync_orchestration._channel_access_row",
                   return_value=("accessible", "flood_wait", "detail", 1100.0, None)), \
             patch("sync.sync_orchestration._core.time.time", return_value=1000.0):
            self.assertTrue(_should_skip_channel_before_sync(sp, ch))
            allowed, _ = _recheck_success_access(sp, "-100123", "telegram:-100123")
            self.assertFalse(allowed)

        with patch("sync.sync_orchestration._channel_access_row",
                   return_value=("accessible", "", "detail", "not-a-timestamp", None)), \
             patch("sync.sync_orchestration._core.time.time", return_value=1000.0):
            self.assertTrue(_should_skip_channel_before_sync(sp, ch))
            allowed, _ = _recheck_success_access(sp, "-100123", "telegram:-100123")
            self.assertFalse(allowed)


if __name__ == "__main__":
    unittest.main()
