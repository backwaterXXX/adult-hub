"""Scan40: the Telegram crawl yields to a viewer, resumes after it, and cannot starve.

Every test here is offline and deterministic. The gate is driven by the real
cross-process playback ledger (a temp file plus a virtual clock) instead of a
stubbed boolean, so the lease TTL, the end-of-stream grace period and a viewer
that vanishes without ever reaching the release path are all under test. The only
simulated work is the crawl itself: a channel id, a virtual duration, and a
durable freshness marker. No database, no network, no media, no service, no
production cache path, and no change to any schedule.
"""
from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

try:  # GitHub CI imports the package; testguard stages the modules flat.
    from common import telegram_playback_activity as activity
    from sync import scanner_playback_yield as scan_yield
except ImportError:  # pragma: no cover - isolated sandbox staging
    import telegram_playback_activity as activity  # type: ignore[no-redef]
    import scanner_playback_yield as scan_yield  # type: ignore[no-redef]

try:
    from sync import sync_orchestration as orchestration
except Exception:  # pragma: no cover - needs the full checkout (GitHub CI)
    orchestration = None

needs_project = unittest.skipUnless(orchestration is not None, "needs the full checkout (GitHub CI)")

LEASE_SECONDS = 30.0
GRACE_SECONDS = 2.0
BEAT_SECONDS = 10.0
CHANNELS = [f"ch{i:02d}" for i in range(12)]


class _Clock:
    """One virtual clock for the ledger, the park loop and the freshness state."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))

    def monotonic(self) -> float:
        return self.now


class _Holder:
    """Scripted viewer for the gate: holds until a virtual instant, or forever."""

    def __init__(self, clock: _Clock, clears_at: float | None = None) -> None:
        self.clock = clock
        self.clears_at = clears_at
        self.reads = 0

    def __call__(self) -> bool:
        self.reads += 1
        return self.clears_at is None or self.clock.now < self.clears_at


class _Logger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _record(self, level, message, *args):
        self.records.append((level, str(message) % args if args else str(message)))

    def debug(self, message, *args, **kwargs):
        self._record("debug", message, *args)

    def info(self, message, *args, **kwargs):
        self._record("info", message, *args)

    def warning(self, message, *args, **kwargs):
        self._record("warning", message, *args)


class _Channel:
    def __init__(self, channel_id: str) -> None:
        self.id = channel_id
        # The crawl loop selects enabled channels; an enabled stub is what the
        # pass was handed, not a convenience of the double.
        self.enabled = True


class _StateConn:
    """Stands in for telegram_channel_state, honouring the ANY(%s) id list."""

    def __init__(self, state: dict[str, float | None] | None = None, *,
                 error: Exception | None = None) -> None:
        self.state = state or {}
        self.error = error
        self.queries = 0
        self._rows: list = []

    def execute(self, sql, params=None):
        self.queries += 1
        if self.error is not None:
            raise self.error
        ids = list(params[0]) if params else []
        self._rows = [(cid, self.state[cid]) for cid in ids if self.state.get(cid) is not None]
        return self

    def fetchall(self):
        return list(self._rows)


def _settings(enabled=True, park=60.0, max_hold=3600.0, poll=1.0):
    return scan_yield.YieldSettings(enabled, park, max_hold, poll)


def _gate(clock, holder, *, settings=None, stop=None, last_advance_age=0.0, logger=None):
    return scan_yield.ScannerPlaybackGate(
        playback_active=holder, yield_config=settings or _settings(),
        clock=clock, sleep=clock.sleep, stop_requested=stop or (lambda: False),
        last_advance_age=last_advance_age, logger=logger)


class YieldSettingsTests(unittest.TestCase):
    def test_priority_is_on_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(scan_yield.yield_settings().enabled)
        with patch.dict(os.environ, {"PLAYBACK_PRIORITY_ENABLED": "off"}, clear=True):
            self.assertFalse(scan_yield.yield_settings().enabled)

    def test_out_of_range_or_malformed_knobs_fall_back(self):
        # A typo must not park a sync pass for a day, and it must not spin it either.
        with patch.dict(os.environ, {"SYNC_SCAN_PLAYBACK_PARK_SECONDS": "99999",
                                     "SYNC_SCAN_PLAYBACK_MAX_HOLD_SECONDS": "junk",
                                     "PLAYBACK_PRIORITY_POLL_SECONDS": "0"}, clear=True):
            settings = scan_yield.yield_settings()
        self.assertEqual(settings.park_seconds, scan_yield.DEFAULT_PARK_SECONDS)
        self.assertEqual(settings.max_hold_seconds, scan_yield.DEFAULT_MAX_HOLD_SECONDS)
        self.assertEqual(settings.poll_seconds, scan_yield.DEFAULT_POLL_SECONDS)

    def test_in_range_values_are_honoured(self):
        with patch.dict(os.environ, {"SYNC_SCAN_PLAYBACK_PARK_SECONDS": "45",
                                     "SYNC_SCAN_PLAYBACK_MAX_HOLD_SECONDS": "600"}, clear=True):
            settings = scan_yield.yield_settings()
        self.assertEqual((settings.park_seconds, settings.max_hold_seconds), (45.0, 600.0))


class CrawlOrderingTests(unittest.TestCase):
    def test_never_crawled_channels_lead_and_ties_keep_config_order(self):
        channels = [_Channel(cid) for cid in "abc"]
        ordered = scan_yield.ordered_channels(channels, {"a": 100.0, "b": None, "c": 100.0},
                                              now=200.0)
        self.assertEqual([ch.id for ch in ordered], ["b", "a", "c"])

    def test_most_overdue_channel_is_crawled_first(self):
        channels = [_Channel(cid) for cid in "abc"]
        ordered = scan_yield.ordered_channels(channels, {"a": 190.0, "b": 110.0, "c": 150.0},
                                              now=200.0)
        self.assertEqual([ch.id for ch in ordered], ["b", "c", "a"])

    def test_epoch_and_timestamp_markers_both_normalize(self):
        stamp = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(scan_yield.to_epoch(int(stamp.timestamp())), stamp.timestamp())
        self.assertEqual(scan_yield.to_epoch(stamp), stamp.timestamp())
        for unusable in (None, True, "yesterday", object()):
            self.assertIsNone(scan_yield.to_epoch(unusable))

    def test_newest_advance_age_ignores_channels_without_history(self):
        self.assertIsNone(scan_yield.newest_advance_age({"a": None, "b": None}, now=500.0))
        self.assertEqual(scan_yield.newest_advance_age({"a": None, "b": 450.0}, now=500.0), 50.0)
        self.assertEqual(scan_yield.newest_advance_age({"a": 900.0}, now=500.0), 0.0)

    def test_freshness_read_is_fail_open(self):
        self.assertEqual(scan_yield.channel_advances(
            _StateConn({"a": 1.0}, error=RuntimeError("x")), ["a"]), {})
        self.assertEqual(scan_yield.channel_advances(None, ["a"]), {})
        self.assertEqual(scan_yield.channel_advances(_StateConn({"a": 5.0}), []), {})
        self.assertEqual(scan_yield.channel_advances(_StateConn({"a": 5.0}), ["a", "b"]),
                         {"a": 5.0, "b": None})

    def test_disabled_policy_costs_the_crawl_nothing(self):
        conn = _StateConn({"a": 1.0, "b": 2.0})
        channels = [_Channel(cid) for cid in "ab"]
        ordered, gate = scan_yield.plan_crawl(channels, conn=conn, playback_active=lambda: True,
                                              yield_config=_settings(enabled=False))
        self.assertIsNone(gate)
        self.assertEqual([ch.id for ch in ordered], ["a", "b"])
        self.assertEqual(conn.queries, 0, "a switched-off policy must not even read state")

    def test_plan_crawl_orders_by_durable_state_and_builds_the_gate(self):
        conn = _StateConn({"a": 990.0, "b": 100.0, "c": None})
        channels = [_Channel(cid) for cid in "abc"]
        ordered, gate = scan_yield.plan_crawl(
            channels, conn=conn, playback_active=lambda: True, now=1000.0,
            yield_config=_settings(), clock=_Clock(0.0), sleep=lambda _s: None)
        self.assertEqual([ch.id for ch in ordered], ["c", "b", "a"])
        # 'a' was crawled 10 virtual seconds ago, so a viewer that will not clear
        # holds this pass instead of spending the allowance immediately.
        self.assertFalse(gate.may_crawl("c"))
        self.assertEqual(gate.summary()["allowance_used"], 0)

    def test_unknown_history_admits_one_channel_instead_of_starving(self):
        clock = _Clock(0.0)
        _ordered, gate = scan_yield.plan_crawl(
            [_Channel(cid) for cid in "ab"], conn=_StateConn({}),
            playback_active=_Holder(clock), yield_config=_settings(park=0.0, max_hold=300.0),
            clock=clock, sleep=clock.sleep, now=1000.0)
        self.assertTrue(gate.may_crawl("a"))
        self.assertEqual(gate.summary()["allowance_used"], 1)


class PlaybackGateTests(unittest.TestCase):
    def test_no_viewer_admits_immediately(self):
        clock = _Clock()
        gate = _gate(clock, lambda: False)
        self.assertTrue(gate.may_crawl("a"))
        self.assertEqual((gate.parked_seconds, gate.held_channels, clock.now), (0.0, 0, 0.0))

    def test_active_viewer_burns_exactly_the_park_budget(self):
        clock = _Clock()
        holder = _Holder(clock)
        gate = _gate(clock, holder)
        self.assertFalse(gate.may_crawl("a"))
        self.assertEqual(clock.now, 60.0)
        self.assertEqual(gate.parked_seconds, 60.0)
        self.assertEqual((gate.held_channels, gate.allowance_used), (1, 0))
        self.assertFalse(gate.stopped)
        self.assertGreater(holder.reads, 1, "the park must re-read the lease, not cache it")

    def test_lease_clearing_mid_park_resumes_without_waiting_the_budget(self):
        clock = _Clock()
        gate = _gate(clock, _Holder(clock, clears_at=25.0))
        self.assertTrue(gate.may_crawl("a"))
        self.assertGreaterEqual(gate.parked_seconds, 25.0)
        self.assertLess(gate.parked_seconds, 28.0)
        self.assertEqual(gate.held_channels, 0)

    def test_zero_park_budget_never_sleeps(self):
        clock = _Clock()
        sleeps: list[float] = []
        gate = _gate(clock, _Holder(clock), settings=_settings(park=0.0))
        gate._sleep = sleeps.append
        self.assertFalse(gate.may_crawl("a"))
        self.assertEqual(sleeps, [])
        self.assertEqual(clock.now, 0.0)

    def test_stop_request_during_the_park_ends_the_wait_early(self):
        clock = _Clock()
        gate = _gate(clock, _Holder(clock), stop=lambda: clock.now >= 10.0)
        self.assertFalse(gate.may_crawl("a"))
        self.assertTrue(gate.stopped)
        # The stop is honoured at the next poll step, so the wait ends shortly after
        # it lands and never uses the whole 60s budget.
        self.assertGreaterEqual(clock.now, 10.0)
        self.assertLess(clock.now, 13.0)
        self.assertLess(gate.parked_seconds, 60.0)

    def test_unreadable_lease_fails_closed(self):
        clock = _Clock()
        logger = _Logger()

        def broken() -> bool:
            raise RuntimeError("ledger unreadable")

        gate = _gate(clock, broken, logger=logger)
        self.assertFalse(gate.may_crawl("a"))
        self.assertEqual(gate.held_channels, 1)
        self.assertTrue(any("lease" in message for _level, message in logger.records))

    def test_endless_viewer_gets_one_channel_per_hold_window(self):
        clock = _Clock()
        gate = _gate(clock, _Holder(clock), settings=_settings(park=60.0, max_hold=300.0))
        admitted = [gate.may_crawl("a") for _ in range(6)]
        # Four channels wait the full 60s budget; the fifth is admitted once the 300s
        # hold window is exhausted. One admission, not a free-for-all.
        self.assertEqual(admitted, [False] * 4 + [True, False])
        self.assertEqual((gate.allowance_used, gate.held_channels, gate.parked_seconds),
                         (1, 5, 360.0))
        self.assertFalse(gate.may_crawl("a"), "the allowance is one-shot per hold window")

    def test_note_crawled_restarts_the_hold_window(self):
        clock = _Clock()
        gate = _gate(clock, _Holder(clock), settings=_settings(park=60.0, max_hold=120.0))
        self.assertFalse(gate.may_crawl("a"))
        self.assertTrue(gate.may_crawl("b"))
        self.assertEqual(gate.allowance_used, 1)
        gate.note_crawled()
        self.assertEqual(gate.crawled, 1)
        self.assertFalse(gate.may_crawl("c"))


class _LedgerEnv:
    """Real playback ledger on a temp path (never the production cache file)."""

    def setUp(self) -> None:
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="scanyield-")
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "playbacks.json")

    def env(self, **extra):
        base = {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": self.path,
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": str(LEASE_SECONDS),
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": str(GRACE_SECONDS),
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "PLAYBACK_PRIORITY_POLL_SECONDS": "1",
        }
        base.update(extra)
        return base


def _session(open_at, end_at=None, beat_until=None):
    """A scripted viewer: opens, optionally releases, and heartbeats until beaten."""
    return {"open_at": float(open_at),
            "end_at": (None if end_at is None else float(end_at)),
            "beat_until": (None if beat_until is None else float(beat_until))}


class _Viewers:
    """Opens, heartbeats and releases scripted sessions on the ledger's own clock."""

    def __init__(self, clock: _Clock, sessions: list[dict]) -> None:
        self.clock = clock
        self._pending = sorted(sessions, key=lambda item: item["open_at"])
        self.active: dict[str, float] = {}
        self._ends: dict[str, float | None] = {}
        self._beats: dict[str, float | None] = {}
        self.opened = 0
        self.released = 0

    def advance(self) -> None:
        now = self.clock.now
        while self._pending and self._pending[0]["open_at"] <= now:
            session = self._pending.pop(0)
            handle = activity.begin_playback()
            self.active[handle] = now
            self._ends[handle] = session["end_at"]
            self._beats[handle] = session["beat_until"]
            self.opened += 1
        for handle, last_beat in list(self.active.items()):
            beaten = self._beats.get(handle)
            if now - last_beat >= BEAT_SECONDS and (beaten is None or now <= beaten):
                activity.refresh_playback(handle)
                self.active[handle] = now
        for handle, end_at in list(self._ends.items()):
            if end_at is not None and now >= end_at and handle in self.active:
                activity.end_playback(handle)
                self.active.pop(handle)
                self._ends.pop(handle, None)
                self._beats.pop(handle, None)
                self.released += 1


class PlaybackScanCompetitionSoakTests(_LedgerEnv, unittest.TestCase):
    """Long, repeatable synthetic competition between viewer sessions and the crawl."""

    CRAWL_SECONDS = 25.0
    PARK = 60.0
    MAX_HOLD = 300.0

    def _soak(self, sessions, *, horizon=7200.0, max_passes=40, enabled=True):
        """Replays sync's crawl loop against the real ledger, in virtual seconds.

        Returns the crawl log as (virtual start, channel id, whether a lease was
        live at that start) plus park and pass-span totals, so the assertions can
        speak about behaviour instead of implementation.
        """
        clock = _Clock(0.0)
        viewers = _Viewers(clock, sessions)

        def _peek() -> bool:
            # A real player heartbeats independently of the scanner, so the scripted
            # sessions advance on every lease read, not only at channel boundaries.
            viewers.advance()
            return bool(activity.has_active_playback())

        state: dict[str, float | None] = dict.fromkeys(CHANNELS)
        conn = _StateConn(state)
        settings = _settings(enabled=enabled, park=self.PARK, max_hold=self.MAX_HOLD)
        crawls: list[tuple[float, str, bool]] = []
        held: list[int] = []
        parked: list[float] = []
        spans: list[float] = []
        passes = 0
        with patch.dict(os.environ, self.env(), clear=False), \
                patch.object(activity, "_now", clock):
            while clock.now < horizon and passes < max_passes:
                passes += 1
                pass_start = clock.now
                viewers.advance()
                ordered, gate = scan_yield.plan_crawl(
                    CHANNELS, conn=conn, playback_active=_peek,
                    yield_config=settings, clock=clock, sleep=clock.sleep, now=clock.now)
                for index, channel_id in enumerate(ordered):
                    viewers.advance()
                    if gate is not None and not gate.may_crawl(channel_id):
                        held.append(len(ordered) - index)
                        break
                    crawls.append((round(clock.now, 2), channel_id,
                                   bool(activity.has_active_playback())))
                    state[channel_id] = clock.now
                    if gate is not None:
                        gate.note_crawled()
                    clock.now += self.CRAWL_SECONDS
                parked.append(round(gate.parked_seconds, 3) if gate is not None else 0.0)
                spans.append(round(clock.now - pass_start, 2))
        return {"clock": clock.now, "crawls": crawls, "held": held, "state": state,
                "parked": parked, "parked_total": round(sum(parked), 3), "spans": spans,
                "passes": passes, "viewers": viewers}

    def _starts(self, crawls):
        return [start for start, _channel, _active in crawls]

    def test_two_overlapping_sessions_hold_the_crawl_and_every_channel_recovers(self):
        result = self._soak([_session(20, 380), _session(120, 300)])
        crawls, held = result["crawls"], result["held"]
        self.assertTrue(crawls)
        # 1) Throttling: while a viewer held, exactly one channel advanced - the
        #    anti-starvation allowance - and no ordinary crawl started.
        during = [row for row in crawls if row[2]]
        self.assertEqual(len(during), 1, f"expected allowance work only, got {crawls}")
        # 2) The scanner waited instead of racing the viewer for bandwidth.
        self.assertGreaterEqual(result["parked_total"], 4 * self.PARK)
        self.assertGreaterEqual(sum(held), 11)
        # 3) No starvation: every channel was crawled inside the horizon.
        self.assertEqual({channel for _t, channel, _a in crawls}, set(CHANNELS))
        self.assertTrue(all(stamp is not None for stamp in result["state"].values()))
        # 4) Safe resume: the last lease is worth no more than 380 + grace, and the
        #    park notices that at its next poll instead of burning its whole budget.
        resumed = [start for start, _c, active in crawls if not active and start > 300.0]
        self.assertTrue(resumed)
        self.assertGreaterEqual(min(resumed), 380.0)
        self.assertLessEqual(min(resumed), 380.0 + GRACE_SECONDS + 6.0)
        # 5) A pass stays bounded, so a stop request still lands in time.
        self.assertLessEqual(max(result["spans"]), len(CHANNELS) * (self.CRAWL_SECONDS + self.PARK))
        # The run really is long: two virtual hours, dozens of passes, hundreds of
        # channel decisions, all replayed deterministically in well under a second.
        self.assertGreaterEqual(result["clock"], 7200.0 - self.CRAWL_SECONDS)
        self.assertGreaterEqual(result["passes"], 20)
        self.assertGreaterEqual(len(crawls), 15 * len(CHANNELS))
        self.assertEqual(result["viewers"].opened, 2)
        self.assertEqual(result["viewers"].released, 2)

    def test_viewer_that_never_says_stop_is_bounded_by_the_lease_ttl(self):
        """A dead connection leaves no end_playback: the lease TTL alone frees us."""
        result = self._soak([_session(10, None, 40.0)], horizon=900.0, max_passes=4)
        starts = self._starts(result["crawls"])
        self.assertGreater(len(starts), 1)
        # The lease opened at 25 (the first channel boundary after 10) and was last
        # beaten at 40: nothing but that TTL keeps the crawl parked, so it resumes
        # right afterwards and never while the lease still counted.
        self.assertGreaterEqual(starts[1], 25.0 + LEASE_SECONDS)
        self.assertLessEqual(starts[1], 40.0 + LEASE_SECONDS + 4.0)
        self.assertLess(starts[1], 25.0 + self.PARK, "the park noticed the expiry itself")
        with patch.dict(os.environ, self.env(), clear=False), \
                patch.object(activity, "_now", _Clock(40.0 + LEASE_SECONDS + 1.0)):
            self.assertFalse(activity.has_active_playback())

    def test_endless_viewer_gets_bounded_work_and_never_the_whole_library(self):
        result = self._soak([_session(5)], horizon=1800.0, max_passes=40)
        crawls = result["crawls"]
        during = [row for row in crawls if row[2]]
        # The viewer never leaves, so every crawl after the first one can only be the
        # anti-starvation allowance: bounded work instead of a frozen catalog, and
        # never more than one channel per hold window.
        self.assertGreaterEqual(len(during), 2)
        self.assertLessEqual(len(during), 1 + int(1800 // self.MAX_HOLD))
        starts = self._starts(crawls)
        gaps = [later - earlier for earlier, later in zip(starts, starts[1:])]
        self.assertGreaterEqual(min(gaps), self.MAX_HOLD - self.CRAWL_SECONDS)
        self.assertGreaterEqual(result["parked_total"], len(during) * self.PARK)
        self.assertLess(len({channel for _t, channel, _a in crawls}), len(CHANNELS))

    def test_flapping_viewer_never_lets_the_crawl_overtake_the_viewer(self):
        sessions = [_session(t, t + 40.0) for t in range(0, 900, 70)]
        result = self._soak(sessions, horizon=2400.0, max_passes=20)
        during = [row for row in result["crawls"] if row[2]]
        self.assertLessEqual(len(during), len(sessions))
        self.assertGreater(result["parked_total"], 0.0)
        self.assertGreaterEqual(len(result["crawls"]), len(CHANNELS),
                                "a flapping viewer must not freeze the library either")

    def test_switched_off_policy_leaves_the_crawl_exactly_as_it_was(self):
        # Regression guard: with the master switch off the crawl keeps its original
        # configured order and never parks, even while a viewer holds a lease.
        result = self._soak([_session(5)], horizon=600.0, max_passes=2, enabled=False)
        crawls = result["crawls"]
        self.assertEqual([channel for _t, channel, _a in crawls][:len(CHANNELS)], CHANNELS)
        self.assertEqual(result["parked_total"], 0.0)
        self.assertEqual(result["held"], [])
        self.assertEqual(self._starts(crawls),
                         [float(index) * self.CRAWL_SECONDS for index in range(len(crawls))])


def _pass_stub(channels):
    return SimpleNamespace(
        conn=_StateConn({}), source_filter=None, skip_telegram_channels=False,
        source_warnings={}, source_errors={}, source_error_details={}, source_durations={},
        collected={}, availability_errors=[], sync_mode="scheduled", channels=channels,
    )


@needs_project
class CrawlWiringTests(unittest.TestCase):
    """CI-only: the real crawl loop consults the gate and labels its deferred tail."""

    def setUp(self) -> None:
        self.synced: list[str] = []
        self.channels = [_Channel(cid) for cid in "abc"]
        patches = [
            patch.object(orchestration._core, "stop_requested", lambda: False),
            patch.object(orchestration._core, "logger", MagicMock()),
            # The access read now runs before the gate, so the wiring test stubs both
            # halves: nothing here is about access state, only about what the gate admits.
            patch.object(orchestration, "_pre_gate_channel_access_check",
                         lambda sp, ch: (False, None)),
            patch.object(orchestration, "_skip_hidden_channel_via_probe",
                         lambda sp, ch, row: False),
            patch.object(orchestration, "_sync_configured_channel",
                         lambda sp, ch, availability_active: self.synced.append(ch.id)),
            patch.object(orchestration, "_run_duplicate_jobs_checkpoint", lambda *a, **k: None),
            patch("sync.telegram_unavailable.reconcile_channel_availability_files",
                  lambda *a, **k: None),
        ]
        for handle in patches:
            handle.start()
            self.addCleanup(handle.stop)

    def _crawl(self, state, *, viewer_active, env=None):
        environ = {"PLAYBACK_PRIORITY_ENABLED": "true",
                   "SYNC_SCAN_PLAYBACK_PARK_SECONDS": "0",
                   "SYNC_SCAN_PLAYBACK_MAX_HOLD_SECONDS": "3600"}
        environ.update(env or {})
        sp = _pass_stub(self.channels)
        sp.conn = _StateConn(state)
        with patch.dict(os.environ, environ, clear=False), \
                patch.object(orchestration.transfer_priority, "playback_lease_active",
                             lambda: viewer_active):
            orchestration._scan_configured_telegram_channels(
                sp, SimpleNamespace(channels=self.channels), None, False)
        return sp

    def test_viewer_active_defers_the_tail_as_a_warning_not_a_failure(self):
        sp = self._crawl({"a": 990.0, "b": 980.0, "c": 970.0}, viewer_active=True)
        self.assertEqual(self.synced, ["c"], "only the allowance channel may advance")
        self.assertEqual(sp.source_warnings, {
            "telegram:a": ["playback_deferred"], "telegram:b": ["playback_deferred"]})
        self.assertEqual(sp.source_errors, {})
        # A deferred source is neither a success nor a failure: it is in warnings,
        # so _finish_sync_pass keeps it out of the failed-source set.
        expected = {"telegram:a", "telegram:b", "telegram:c"}
        failed = expected - set(sp.source_warnings) - {"telegram:c"}
        self.assertEqual(failed, set())

    def test_idle_viewer_crawls_in_need_order_without_labels(self):
        sp = self._crawl({"a": 990.0, "b": 100.0, "c": 500.0}, viewer_active=False)
        self.assertEqual(self.synced, ["b", "c", "a"])
        self.assertEqual(sp.source_warnings, {})

    def test_missing_freshness_keeps_the_configured_order(self):
        sp = self._crawl({}, viewer_active=False)
        self.assertEqual(self.synced, ["a", "b", "c"])
        self.assertEqual(sp.source_warnings, {})

    def test_unreadable_state_does_not_break_the_pass(self):
        sp = _pass_stub(self.channels)
        sp.conn = _StateConn({}, error=RuntimeError("no state table"))
        with patch.dict(os.environ, {"PLAYBACK_PRIORITY_ENABLED": "true",
                                     "SYNC_SCAN_PLAYBACK_PARK_SECONDS": "0"}, clear=False), \
                patch.object(orchestration.transfer_priority, "playback_lease_active",
                             lambda: False):
            orchestration._scan_configured_telegram_channels(
                sp, SimpleNamespace(channels=self.channels), None, False)
        self.assertEqual(self.synced, ["a", "b", "c"])

    def test_legacy_crawl_yields_too(self):
        synced: list[str] = []
        sp = _pass_stub([])
        sp.conn = MagicMock()
        with patch.dict(os.environ, {"PLAYBACK_PRIORITY_ENABLED": "true",
                                     "SYNC_SCAN_PLAYBACK_PARK_SECONDS": "0"}, clear=False), \
                patch.object(orchestration._core, "TELEGRAM_CHANNELS", [" one ", "", "two"]), \
                patch.object(orchestration._core, "TELEGRAM_MAX_PAGES", 2), \
                patch.object(orchestration, "_sync_legacy_channel",
                             lambda sp_arg, name: synced.append(name)), \
                patch.object(orchestration.transfer_priority, "playback_lease_active",
                             lambda: True):
            orchestration._scan_legacy_telegram_channels(sp)
        self.assertEqual(synced, ["one"], "the allowance admits exactly one legacy channel")
        self.assertEqual(sp.source_warnings, {"telegram:two": ["playback_deferred"]})


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
