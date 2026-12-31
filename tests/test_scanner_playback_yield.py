"""Deterministic virtual-clock tests for Telegram crawl playback yield (hy-load840)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from common import telegram_playback_activity as activity
from common import transfer_priority
from common.config_loader import AppConfig, SourceConfig, TelegramChannelConfig
from sync import scanner_playback_yield as scanner_yield
from tests.test_sync_orchestration import SyncPassHarness, sync_orchestration


class VirtualClock:
    """Deterministic virtual clock where sleep() advances monotonic and wall time."""

    def __init__(self, start: float = 10_000.0, wall_start: float = 1_700_000_000.0) -> None:
        self.monotonic_now = float(start)
        self.wall_now = float(wall_start)
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.monotonic_now

    def time(self) -> float:
        return self.wall_now

    def sleep(self, seconds: float) -> None:
        duration = max(0.0, float(seconds))
        self.sleeps.append(duration)
        self.monotonic_now += duration
        self.wall_now += duration

    def advance(self, seconds: float) -> None:
        duration = float(seconds)
        self.monotonic_now += duration
        self.wall_now += duration


class _StateConn:
    """Minimal connection double answering crawl freshness and channel access queries."""

    closed = False

    def __init__(self, advances=None, access_rows=None, *, fail_state: bool = False) -> None:
        self.advances = dict(advances or {})
        self.access_rows = dict(access_rows or {})
        self.fail_state = fail_state

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql, params=None):
        if "FROM telegram_channel_state" in sql:
            if self.fail_state:
                raise RuntimeError("telegram_channel_state unavailable")
            ids = list((params or ([],))[0] or [])
            rows = [(cid, self.advances[cid]) for cid in ids if cid in self.advances]
            return SimpleNamespace(fetchall=lambda: rows)
        if "FROM telegram_channel_access" in sql:
            aliases = list((params or ([],))[0] or [])
            rows = [self.access_rows[a] for a in aliases if a in self.access_rows]
            return SimpleNamespace(
                fetchall=lambda: rows,
                fetchone=lambda: (rows[0] if rows else None),
            )
        if "FROM videos" in sql:
            return SimpleNamespace(fetchall=lambda: [])
        raise AssertionError(f"Unexpected SQL in yield harness: {sql}")


class TestScannerPlaybackGateVirtualClock(unittest.TestCase):
    """Unit coverage for ScannerPlaybackGate and plan_crawl under a virtual clock."""

    def _gate(self, clock: VirtualClock, *, playback_active, park_seconds: float = 90.0,
              max_hold_seconds: float = 3600.0, poll_seconds: float = 0.5,
              last_advance_age: float | None = 10.0, history_known: bool = True,
              stop_requested=None):
        cfg = scanner_yield.YieldSettings(
            enabled=True,
            park_seconds=park_seconds,
            max_hold_seconds=max_hold_seconds,
            poll_seconds=poll_seconds,
        )
        return scanner_yield.ScannerPlaybackGate(
            playback_active=playback_active,
            yield_config=cfg,
            clock=clock.monotonic,
            sleep=clock.sleep,
            stop_requested=stop_requested,
            last_advance_age=last_advance_age,
            history_known=history_known,
        )

    def test_idle_viewer_admits_without_parking_or_allowance(self):
        clock = VirtualClock()
        gate = self._gate(clock, playback_active=lambda: False, last_advance_age=10.0)

        self.assertTrue(gate.may_crawl("ch-active"))
        gate.note_crawled()

        self.assertEqual(clock.sleeps, [])
        self.assertEqual(gate.parked_seconds, 0.0)
        self.assertEqual(gate.allowance_used, 0)
        self.assertEqual(gate.held_channels, 0)
        self.assertEqual(gate.crawled, 1)

    def test_active_viewer_ending_mid_park_resumes_without_spending_allowance(self):
        clock = VirtualClock()
        checks = {"n": 0}

        def active():
            checks["n"] += 1
            # True initially + first 2 poll checks, then False on the 3rd poll.
            return checks["n"] <= 3

        gate = self._gate(clock, playback_active=active, last_advance_age=5000.0)

        self.assertTrue(gate.may_crawl("ch-active"))
        self.assertEqual(clock.sleeps, [0.5, 0.75])
        self.assertAlmostEqual(gate.parked_seconds, 1.25)
        self.assertEqual(gate.allowance_used, 0)

    def test_lease_error_fails_closed_and_parks_before_deferring(self):
        clock = VirtualClock()

        def broken_lease():
            raise RuntimeError("lease ledger unreadable")

        gate = self._gate(clock, playback_active=broken_lease, last_advance_age=60.0)

        self.assertFalse(gate.may_crawl("ch-active"))
        self.assertAlmostEqual(gate.parked_seconds, 90.0)
        self.assertAlmostEqual(sum(clock.sleeps), 90.0)
        self.assertEqual(gate.held_channels, 1)
        self.assertEqual(gate.allowance_used, 0)

    def test_corrupt_ledger_file_fails_closed_with_virtual_clock(self):
        clock = VirtualClock()
        with tempfile.TemporaryDirectory(prefix="yield-lease-err-") as tmpdir:
            ledger = Path(tmpdir) / "active-playbacks.json"
            ledger.write_text("{corrupt", encoding="utf-8")
            with patch.dict(os.environ, {
                "TELEGRAM_PLAYBACK_ACTIVITY_PATH": str(ledger),
                "TELEGRAM_PLAYBACK_ERROR_GRACE_SECONDS": "120",
            }), patch.object(activity, "_now", clock.time), \
                 patch.object(activity, "_READ_ERROR_SINCE", {}):
                gate = self._gate(
                    clock,
                    playback_active=transfer_priority.playback_lease_active,
                    last_advance_age=60.0,
                )
                self.assertFalse(gate.may_crawl("ch-active"))
                self.assertAlmostEqual(gate.parked_seconds, 90.0)
                self.assertEqual(gate.held_channels, 1)

    def test_crawl_state_error_never_spends_anti_starvation_allowance(self):
        clock = VirtualClock()
        conn = _StateConn(fail_state=True)
        cfg = scanner_yield.YieldSettings(
            enabled=True, park_seconds=30.0, max_hold_seconds=3600.0, poll_seconds=0.5,
        )
        ordered, gate = scanner_yield.plan_crawl(
            ["ch-1", "ch-2"],
            conn=conn,
            playback_active=lambda: True,
            clock=clock.monotonic,
            sleep=clock.sleep,
            now=clock.time(),
            yield_config=cfg,
        )

        self.assertEqual(ordered, ["ch-1", "ch-2"])
        self.assertFalse(gate.may_crawl("ch-1"))
        self.assertEqual(gate.allowance_used, 0)
        self.assertEqual(gate.held_channels, 1)
        self.assertAlmostEqual(gate.parked_seconds, 30.0)

    def test_long_session_admits_one_channel_per_pass_and_rotates_next_pass(self):
        clock = VirtualClock()
        advances = {
            "ch-1": clock.time() - 3650.0,
            "ch-2": clock.time() - 4200.0,
            "ch-3": clock.time() - 3800.0,
        }
        conn = _StateConn(advances=advances)
        cfg = scanner_yield.YieldSettings(
            enabled=True, park_seconds=90.0, max_hold_seconds=3600.0, poll_seconds=0.5,
        )

        ordered, gate = scanner_yield.plan_crawl(
            ["ch-1", "ch-2", "ch-3"],
            conn=conn,
            playback_active=lambda: True,
            clock=clock.monotonic,
            sleep=clock.sleep,
            now=clock.time(),
            yield_config=cfg,
        )
        # Most overdue goes first.
        self.assertEqual(ordered, ["ch-2", "ch-3", "ch-1"])

        self.assertTrue(gate.may_crawl("ch-2"))
        gate.note_crawled()
        advances["ch-2"] = clock.time()

        # Second channel in the same pass is deferred after parking.
        self.assertFalse(gate.may_crawl("ch-3"))
        self.assertEqual(gate.allowance_used, 1)
        self.assertEqual(gate.crawled, 1)
        self.assertEqual(gate.held_channels, 1)
        self.assertAlmostEqual(gate.parked_seconds, 180.0)

        # Even if another max_hold_seconds elapses in the same pass, budget stays 1.
        clock.advance(4000.0)
        self.assertFalse(gate.may_crawl("ch-1"))
        self.assertEqual(gate.allowance_used, 1)
        self.assertEqual(gate.held_channels, 2)

        # Next pass after another hold window advances the next overdue channel (ch-3).
        clock.advance(3700.0)
        conn2 = _StateConn(advances=advances)
        ordered2, gate2 = scanner_yield.plan_crawl(
            ["ch-1", "ch-2", "ch-3"],
            conn=conn2,
            playback_active=lambda: True,
            clock=clock.monotonic,
            sleep=clock.sleep,
            now=clock.time(),
            yield_config=cfg,
        )
        self.assertEqual(ordered2, ["ch-3", "ch-1", "ch-2"])
        self.assertTrue(gate2.may_crawl("ch-3"))
        self.assertEqual(gate2.allowance_used, 1)


class TestSyncOrchestrationPlaybackYield(SyncPassHarness):
    """End-to-end orchestration tests for hy-load840 with a virtual clock."""

    def _configure(self, channels, clock: VirtualClock, conn: _StateConn, *,
                   park_seconds: str = "90", max_hold_seconds: str = "3600"):
        cfg = AppConfig(sources={
            "telegram": SourceConfig(provider="telegram", channels=channels),
        })
        self.use_core(config=cfg)
        self.core.time = clock
        self.sink("init_db").result = conn
        self.stack.enter_context(patch.dict(os.environ, {
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "SYNC_SCAN_PLAYBACK_PARK_SECONDS": park_seconds,
            "SYNC_SCAN_PLAYBACK_MAX_HOLD_SECONDS": max_hold_seconds,
            "PLAYBACK_PRIORITY_POLL_SECONDS": "0.5",
        }))
        return cfg

    def test_skipped_channels_do_not_consume_parking_or_allowance_before_active_channel(self):
        clock = VirtualClock()
        channels = [
            TelegramChannelConfig(id="ch-withdrawn", studio="Withdrawn"),
            TelegramChannelConfig(id="ch-disabled", studio="Disabled"),
            TelegramChannelConfig(id="ch-cooldown", studio="Cooldown"),
            TelegramChannelConfig(id="ch-active", studio="Active"),
        ]
        # Give skipped channels older timestamps so they appear first in crawl order.
        conn = _StateConn(
            advances={
                "ch-withdrawn": clock.time() - 10_000.0,
                "ch-disabled": clock.time() - 9_000.0,
                "ch-cooldown": clock.time() - 8_000.0,
                "ch-active": clock.time() - 4_000.0,
            },
            access_rows={
                "ch-withdrawn": ("withdrawn", "channel_restricted", "restricted", None, None),
                "ch-disabled": ("disabled", "channel_disabled", "disabled", None, None),
                "ch-cooldown": ("unknown", "transient_error", "flood", clock.time() + 600.0, None),
            },
        )
        self._configure(channels, clock, conn)

        with patch.object(sync_orchestration.transfer_priority, "playback_lease_active", return_value=True):
            self.assertTrue(self.sync())

        self.assertEqual(self.scanned_channels(), ["ch-active"])
        # Only ch-active parked (90s); skipped channels caused 0s parking and spent 0 allowance.
        self.assertAlmostEqual(sum(clock.sleeps), 90.0)
        self.assertTrue(self.rows()["telegram:ch-active"]["success"])
        self.assertEqual(self.rows()["telegram:ch-withdrawn"]["warnings"], ["withdrawn:channel_restricted"])
        self.assertEqual(self.rows()["telegram:ch-disabled"]["warnings"], ["disabled:channel_disabled"])
        self.assertEqual(self.rows()["telegram:ch-cooldown"]["warnings"], ["unknown:transient_error"])
        self.assertTrue(self.core.logger.has(
            "'parked_seconds': 90.0, 'held_channels': 0, 'allowance_used': 1, 'crawled': 1", "info"
        ))

    def test_all_skipped_channels_never_park_or_touch_allowance(self):
        clock = VirtualClock()
        channels = [
            TelegramChannelConfig(id="ch-withdrawn", studio="Withdrawn"),
            TelegramChannelConfig(id="ch-cooldown", studio="Cooldown"),
        ]
        conn = _StateConn(
            advances={"ch-withdrawn": clock.time() - 5000.0, "ch-cooldown": clock.time() - 5000.0},
            access_rows={
                "ch-withdrawn": ("withdrawn", "channel_restricted", "restricted", None, None),
                "ch-cooldown": ("hidden", "channel_private_unknown", "private", clock.time() + 300.0, None),
            },
        )
        self._configure(channels, clock, conn)

        with patch.object(sync_orchestration.transfer_priority, "playback_lease_active", return_value=True), \
             patch.object(sync_orchestration, "_probe_channel_via_resolver") as probe:
            self.assertTrue(self.sync())

        self.assertEqual(self.scanned_channels(), [])
        self.assertEqual(clock.sleeps, [])
        probe.assert_not_called()
        self.assertTrue(self.core.logger.has(
            "'parked_seconds': 0.0, 'held_channels': 0, 'allowance_used': 0, 'crawled': 0", "info"
        ))

    def test_hidden_channel_with_expired_retry_does_not_probe_before_gate_when_deferred(self):
        clock = VirtualClock()
        channels = [TelegramChannelConfig(id="ch-hidden", studio="Hidden")]
        conn = _StateConn(
            advances={"ch-hidden": clock.time() - 60.0},
            access_rows={
                "ch-hidden": ("hidden", "channel_private_unknown", "private", clock.time() - 10.0, None),
            },
        )
        self._configure(channels, clock, conn)

        with patch.object(sync_orchestration.transfer_priority, "playback_lease_active", return_value=True), \
             patch.object(sync_orchestration, "_probe_channel_via_resolver") as probe:
            self.assertTrue(self.sync())

        probe.assert_not_called()
        self.assertEqual(self.scanned_channels(), [])
        self.assertAlmostEqual(sum(clock.sleeps), 90.0)
        self.assertEqual(self.rows()["telegram:ch-hidden"]["warnings"], ["playback_deferred"])

    def test_hidden_channel_with_expired_retry_probes_only_after_gate_admits(self):
        clock = VirtualClock()
        start_mono = clock.monotonic()
        probe_times: list[float] = []
        channels = [TelegramChannelConfig(id="ch-hidden", studio="Hidden")]
        conn = _StateConn(
            advances={"ch-hidden": clock.time() - 4000.0},
            access_rows={
                "ch-hidden": ("hidden", "channel_private_unknown", "private", clock.time() - 10.0, None),
            },
        )
        self._configure(channels, clock, conn)

        def probe(_channel_id):
            probe_times.append(clock.monotonic())
            conn.access_rows["ch-hidden"] = ("accessible", "", "", None, None)
            return {"status": "accessible", "channel_status": "accessible"}

        with patch.object(sync_orchestration.transfer_priority, "playback_lease_active", return_value=True), \
             patch.object(sync_orchestration, "_probe_channel_via_resolver", side_effect=probe):
            self.assertTrue(self.sync())

        self.assertEqual(len(probe_times), 1)
        self.assertGreaterEqual(probe_times[0], start_mono + 90.0)
        self.assertEqual(self.scanned_channels(), ["ch-hidden"])
        self.assertTrue(self.rows()["telegram:ch-hidden"]["success"])

    def test_source_filter_excludes_unselected_channel_freshness_from_gate(self):
        clock = VirtualClock()
        channels = [
            TelegramChannelConfig(id="ch-recent", studio="Recent"),
            TelegramChannelConfig(id="ch-target", studio="Target"),
        ]
        conn = _StateConn(
            advances={
                "ch-recent": clock.time() - 10.0,
                "ch-target": clock.time() - 5000.0,
            },
        )
        self._configure(channels, clock, conn)

        with patch.object(sync_orchestration.transfer_priority, "playback_lease_active", return_value=True):
            self.assertTrue(self.sync(source_filter="ch-target"))

        self.assertEqual(self.scanned_channels(), ["ch-target"])
        self.assertAlmostEqual(sum(clock.sleeps), 90.0)

    def test_lease_error_in_orchestration_skips_excluded_and_defers_active_channel(self):
        clock = VirtualClock()
        channels = [
            TelegramChannelConfig(id="ch-withdrawn", studio="Withdrawn"),
            TelegramChannelConfig(id="ch-active-1", studio="Active 1"),
            TelegramChannelConfig(id="ch-active-2", studio="Active 2"),
        ]
        conn = _StateConn(
            advances={
                "ch-withdrawn": clock.time() - 5000.0,
                "ch-active-1": clock.time() - 120.0,
                "ch-active-2": clock.time() - 60.0,
            },
            access_rows={
                "ch-withdrawn": ("withdrawn", "channel_restricted", "restricted", None, None),
            },
        )
        self._configure(channels, clock, conn)

        def broken_lease():
            raise RuntimeError("lease file locked")

        with patch.object(sync_orchestration.transfer_priority, "playback_lease_active", side_effect=broken_lease):
            self.assertTrue(self.sync())

        self.assertEqual(self.scanned_channels(), [])
        self.assertAlmostEqual(sum(clock.sleeps), 90.0)
        self.assertEqual(self.rows()["telegram:ch-withdrawn"]["warnings"], ["withdrawn:channel_restricted"])
        self.assertEqual(self.rows()["telegram:ch-active-1"]["warnings"], ["playback_deferred"])
        self.assertEqual(self.rows()["telegram:ch-active-2"]["warnings"], ["playback_deferred"])

    def test_long_session_in_orchestration_crawls_one_active_channel_and_defers_rest(self):
        clock = VirtualClock()
        channels = [
            TelegramChannelConfig(id="ch-1", studio="One"),
            TelegramChannelConfig(id="ch-2", studio="Two"),
            TelegramChannelConfig(id="ch-3", studio="Three"),
        ]
        conn = _StateConn(
            advances={
                "ch-1": clock.time() - 3700.0,
                "ch-2": clock.time() - 5000.0,
                "ch-3": clock.time() - 4000.0,
            },
        )
        self._configure(channels, clock, conn)

        with patch.object(sync_orchestration.transfer_priority, "playback_lease_active", return_value=True):
            self.assertTrue(self.sync())

        # ch-2 is oldest so it consumes the single anti-starvation allowance;
        # ch-3 parks and is denied, deferring ch-3 and ch-1.
        self.assertEqual(self.scanned_channels(), ["ch-2"])
        self.assertAlmostEqual(sum(clock.sleeps), 180.0)
        self.assertTrue(self.rows()["telegram:ch-2"]["success"])
        self.assertEqual(self.rows()["telegram:ch-3"]["warnings"], ["playback_deferred"])
        self.assertEqual(self.rows()["telegram:ch-1"]["warnings"], ["playback_deferred"])


if __name__ == "__main__":
    unittest.main()
