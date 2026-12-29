"""Regression: the configurable pace of face-analysis supply (pace-822).

Everything here runs on stubs - no network, no scan, no production state. The point
of the suite is the shape of the promise, not the arithmetic:

* the profile is **off** until somebody says otherwise, and switching it off returns
  the exact standing batch of 20 (``test_profile_off_changes_nothing``);
* an **unknown** is a reason to stay careful, never to guess: a governor that cannot
  be read, telemetry it labels a guess, an unreadable queue, a queue depth that is not a
  depth, a per-film cost nobody measured, a corrupt state file all return the batch to the
  base and give the accumulated climb back;
* a viewer **contracts** the supply immediately and recovery is only ever gradual,
  step by step, with a dwell between steps;
* the **hard limits stay**: the daily byte budget is read and can only ever shrink
  the offer, the ceiling of 100 cannot be configured away, and the schedule and the
  tool both fall back to the standing batch when the profile misbehaves;
* a **day** of cron runs behaves as the rules above claim, including viewer breaks,
  empty queues, failures, budget tightness and queue overload.

The database class needs ``TEST_DATABASE_URL`` pointing at a disposable cluster (it
skips otherwise); the rest needs neither a database nor a network.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import common.face_pace as pace
from common.config_loader import ConfigError, SyncConfig, _parse_sync_section

try:
    from tests.pg_helper import PgTestCase
except ImportError:  # the suite also runs with tests/ on sys.path
    from pg_helper import PgTestCase

CRON_HOURS = tuple(range(6, 21))          # "0 6-20 * * *" -> 15 dispatches a day
CRON_GAP_SECONDS = 3600.0
AVG_BYTES = 75_590_000                    # measured mean transfer of one fingerprinted film
DAILY_BUDGET = 30_000_000_000             # TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET (30 GB)
AFFORDABLE_FILMS = DAILY_BUDGET // AVG_BYTES   # what one day can pay for, budget alone


class Clock:
    def __init__(self, now: float = 1_700_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def known_snapshot(**overrides) -> dict:
    """A governor snapshot that says "I measured something and the host is idle"."""
    base = {
        "enabled": True,
        "level": 0,
        "reasons": [],
        "cpu_utilization": 0.04,
        "memory_utilization": 0.20,
        "playback_active_proxy": False,
        "playback_telemetry": "lease-approximate",
        "cgroup_source": "fake-shared",
        "transitions": 0,
        "deferred_groups": [],
    }
    base.update(overrides)
    return base


class FakeGovernor:
    """A governor whose answers are the scenario, with the real ladder applied.

    ``batch_size`` mirrors ``AdaptiveResourceGovernor.batch_size`` so the coupling is
    exercised here; ``test_the_real_governor_ladder_is_what_this_stub_mirrors`` proves
    the mirror against the real object rather than trusting it.
    """

    def __init__(self, snapshot: dict | None = None, *, raises: bool = False,
                 blocked: bool = False, floor_answers: bool = True):
        self.snapshot_value = snapshot
        self.raises = raises
        self.blocked = blocked
        self.floor_answers = floor_answers
        self.batch_calls: list[int] = []
        self.defer_calls: list[str] = []
        self.floor_calls = 0

    def snapshot(self) -> dict | None:
        if self.raises:
            raise RuntimeError("governor exploded")
        return self.snapshot_value

    def should_defer(self, group: str) -> bool:
        """Recorded so a test can prove the profile never spends this allowance."""
        self.defer_calls.append(str(group))
        return False

    def new_background_blocked(self) -> bool:
        """``AdaptiveResourceGovernor.new_background_blocked``, i.e. the disk floor."""
        self.floor_calls += 1
        if self.raises or not self.floor_answers:
            raise RuntimeError("floor unreadable")
        return self.blocked

    def batch_size(self, requested: int) -> int:
        self.batch_calls.append(int(requested))
        if self.blocked:
            # The real ladder answers zero only for the disk floor; everything above it
            # is >= 1. Mirrored here so a stub cannot invent a second reason to stop.
            return 0
        level = int((self.snapshot_value or {}).get("level") or 0)
        divisor = {1: 2, 2: 4, 3: max(1, int(requested))}.get(level, 1)
        return max(1, int(requested) // divisor)


class FakeResult:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [] if self._row is None else [self._row]


class FakeConn:
    """Answers the two reads the profile makes, or fails like a broken connection."""

    def __init__(self, pending=None, avg_bytes=None, avg_seconds=None, *, fails=False):
        self.pending = pending
        self.avg_bytes = avg_bytes
        self.avg_seconds = avg_seconds
        self.fails = fails
        self.reads: list[str] = []

    def execute(self, sql, params=None):
        self.reads.append(sql)
        if self.fails:
            raise RuntimeError("database unreachable")
        if "video_face_analysis_jobs" in sql:
            return FakeResult((self.pending,))
        return FakeResult((100 if self.avg_bytes is not None else 0,
                           self.avg_bytes, self.avg_seconds))

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class PaceTestCase(unittest.TestCase):
    """Environment isolation and a scratch state file for every test."""

    def setUp(self) -> None:
        super().setUp()
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for key in [name for name in os.environ if name.startswith("FACE_PACE_")]:
            del os.environ[key]
        os.environ.pop("TELEGRAM_PHASH_BATCH_SIZE", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = str(Path(self.tmp.name) / "face-pace-state.json")
        # The wiring helpers consult the process-wide governor, and a single streamed
        # response leaves that singleton above level 0 for its resume dwell, so an exact
        # batch size would otherwise depend on which module ran last in this process.
        # Tests that exercise the ladder build their own governor and pass it in.
        ambient = patch("common.face_pace._default_governor",
                        return_value=FakeGovernor(known_snapshot()))
        ambient.start()
        self.addCleanup(ambient.stop)

    def settings(self, **overrides) -> pace.PaceSettings:
        values = {"enabled": True, "base_batch": 20, "max_batch": 100, "step": 20,
                  "raise_after_seconds": 900.0, "budget_headroom": 0.10,
                  "queue_backlog_limit": 300, "state_path": self.state_path}
        values.update(overrides)
        return pace.PaceSettings(**values)

    def rich_facts(self, **overrides) -> pace.PaceFacts:
        values = {"snapshot": known_snapshot(), "pending_jobs": 100,
                  "avg_bytes_per_film": float(AVG_BYTES),
                  "remaining_daily_bytes": DAILY_BUDGET}
        values.update(overrides)
        return pace.PaceFacts(**values)


class SettingsTests(PaceTestCase):
    def test_the_profile_is_off_until_an_operator_says_otherwise(self):
        self.assertFalse(pace.load_settings(SyncConfig()).enabled)
        self.assertEqual(pace.load_settings(SyncConfig()).base_batch, 20)
        self.assertEqual(pace.load_settings(SyncConfig()).max_batch, 100)

    def test_environment_switches_turn_the_profile_on_and_off(self):
        with patch.dict(os.environ, {"FACE_PACE_ENABLED": "true", "FACE_PACE_BASE_BATCH": "25",
                                     "FACE_PACE_MAX_BATCH": "60", "FACE_PACE_STEP": "5",
                                     "FACE_PACE_RAISE_AFTER_SECONDS": "1800"}):
            settings = pace.load_settings(SyncConfig())
        self.assertTrue(settings.enabled)
        self.assertEqual((settings.base_batch, settings.max_batch, settings.step), (25, 60, 5))
        self.assertEqual(settings.raise_after_seconds, 1800.0)
        with patch.dict(os.environ, {"FACE_PACE_ENABLED": "false"}):
            self.assertFalse(pace.load_settings(SyncConfig()).enabled)

    def test_a_broken_environment_value_narrows_the_profile_instead_of_widening_it(self):
        with patch.dict(os.environ, {"FACE_PACE_ENABLED": "maybe", "FACE_PACE_BASE_BATCH": "lots",
                                     "FACE_PACE_MAX_BATCH": "900", "FACE_PACE_STEP": "-4",
                                     "FACE_PACE_RAISE_AFTER_SECONDS": "nan"}):
            settings = pace.load_settings(SyncConfig())
        self.assertFalse(settings.enabled)          # "maybe" is not a yes
        self.assertEqual(settings.base_batch, 20)   # garbage keeps the default
        self.assertEqual(settings.max_batch, 100)   # the ceiling cannot be negotiated
        self.assertEqual(settings.step, 1)          # a negative step becomes the smallest
        self.assertEqual(settings.raise_after_seconds, 900.0)

    def test_clamp_settings_cannot_be_asked_for_more_than_the_ceiling(self):
        clamped = pace.clamp_settings(self.settings(base_batch=500, max_batch=10_000, step=9999,
                                                    budget_headroom=-1, queue_backlog_limit=0))
        self.assertEqual((clamped.base_batch, clamped.max_batch, clamped.step), (100, 100, 100))
        self.assertEqual(clamped.budget_headroom, 0.0)
        self.assertEqual(clamped.queue_backlog_limit, 1)

    def test_the_base_batch_stays_the_floor_when_the_window_is_anchored_on_it(self):
        # An operator who set TELEGRAM_PHASH_BATCH_SIZE=40 must not be downgraded to 20
        # by turning the profile on; the profile widens the window above what is there.
        settings = pace._with_base(self.settings(base_batch=20, max_batch=60), 40)
        self.assertEqual((settings.base_batch, settings.max_batch), (40, 60))
        self.assertEqual(pace._with_base(settings, None).base_batch, 40)
        self.assertEqual(pace._with_base(settings, 7).base_batch, 7)

    def test_the_config_loader_rejects_a_profile_that_asks_for_more_than_the_ceiling(self):
        for bad in ({"face_pace_max_batch": 500},
                    {"face_pace_base_batch": 150, "face_pace_max_batch": 100},
                    {"face_pace_enabled": "yes"},
                    {"face_pace_state_path": "  "}):
            with self.assertRaises(ConfigError, msg=str(bad)):
                _parse_sync_section(bad)
        ok = _parse_sync_section({"face_pace_enabled": True, "face_pace_max_batch": 100,
                                 "face_pace_step": 20, "face_pace_raise_after_seconds": 900,
                                 "face_pace_state_path": "/tmp/pace.json"})
        self.assertTrue(ok.face_pace_enabled)
        self.assertEqual(ok.face_pace_state_path, "/tmp/pace.json")

    def test_settings_read_the_sync_section_it_was_given(self):
        sync = SimpleNamespace(face_pace_enabled=True, face_pace_base_batch=30,
                              face_pace_max_batch=90, face_pace_step=10,
                              face_pace_raise_after_seconds=600, face_pace_budget_headroom=0.25,
                              face_pace_queue_backlog_limit=50, face_pace_state_path="/tmp/a")
        settings = pace.load_settings(sync)
        self.assertEqual((settings.base_batch, settings.max_batch, settings.step), (30, 90, 10))
        self.assertEqual(settings.queue_backlog_limit, 50)
        self.assertEqual(settings.state_path, "/tmp/a")


class TelemetryTests(PaceTestCase):
    def test_an_unlabelled_or_absent_reading_holds_the_batch_at_the_base(self):
        for snapshot in (None, {}, {"enabled": False},
                        known_snapshot(cgroup_source="unavailable"),
                        known_snapshot(cpu_utilization=None),
                        known_snapshot(memory_utilization=None),
                        known_snapshot(playback_telemetry="error-conservative"),
                        known_snapshot(reasons=["metrics_partial"])):
            facts = self.rich_facts(snapshot=snapshot)
            decision = pace.decide(self.settings(), facts, ramp_index=4,
                                   last_raise_at=None, now=1000.0)
            self.assertEqual(decision.batch, 20, str(snapshot))
            self.assertIn("telemetry_unknown", decision.reasons)
            self.assertEqual(decision.ramp_index, 0)   # an unknown also drops the ramp

    def test_the_governor_being_unreadable_is_an_unknown_too(self):
        self.assertFalse(pace.telemetry_is_known(known_snapshot(enabled=False)))
        self.assertTrue(pace.telemetry_is_known(known_snapshot()))

    def test_a_governor_that_raises_is_caught_and_read_as_unknown(self):
        self.assertIsNone(pace.governor_snapshot(FakeGovernor(None, raises=True)))

    def test_the_stub_ladder_matches_the_real_governor(self):
        from common.adaptive_throttle import AdaptiveResourceGovernor, GovernorSettings
        for level, expected in ((0, 100), (1, 50), (2, 25), (3, 1)):
            governor = AdaptiveResourceGovernor(playback_active=lambda: False,
                                                settings=GovernorSettings(),
                                                clock=lambda: 0.0)
            governor._level = level
            with patch.object(AdaptiveResourceGovernor, "_refresh", lambda self: 0.0), \
                    patch.object(AdaptiveResourceGovernor, "_enabled", lambda self: True):
                self.assertEqual(governor.batch_size(100), expected, f"real level {level}")
            self.assertEqual(FakeGovernor(known_snapshot(level=level)).batch_size(100),
                             expected, f"stub level {level}")


class RampTests(PaceTestCase):
    def decide(self, facts, *, ramp_index=0, last_raise_at=None, now=1000.0, settings=None):
        return pace.decide(settings or self.settings(), facts, ramp_index=ramp_index,
                           last_raise_at=last_raise_at, now=now)

    def test_an_idle_day_climbs_one_step_at_a_time_and_never_past_the_ceiling(self):
        facts = self.rich_facts()
        batches, index = [], 0
        for step in range(8):
            decision = self.decide(facts, ramp_index=index, last_raise_at=None)
            batches.append(decision.batch)
            index = decision.ramp_index
            self.assertIn("ramp_up", decision.reasons)
        self.assertEqual(batches[:6], [40, 60, 80, 100, 100, 100])
        self.assertEqual(batches[6:], [100, 100])

    def test_the_dwell_spaces_the_steps(self):
        facts = self.rich_facts()
        held = self.decide(facts, ramp_index=1, last_raise_at=1000.0 - 899.0, now=1000.0)
        self.assertEqual((held.batch, held.raised), (40, False))
        self.assertEqual(held.reasons, ("dwell",))
        stepped = self.decide(facts, ramp_index=1, last_raise_at=1000.0 - 901.0, now=1000.0)
        self.assertEqual((stepped.batch, stepped.raised), (60, True))

    def test_a_configured_smaller_window_is_respected(self):
        settings = self.settings(base_batch=10, step=5, max_batch=25)
        index, seen = 0, []
        for _ in range(5):
            decision = pace.decide(settings, self.rich_facts(), ramp_index=index,
                                   last_raise_at=None, now=1000.0)
            seen.append(decision.batch)
            index = decision.ramp_index
        self.assertEqual(seen[:4], [15, 20, 25, 25])

    def test_a_step_that_never_existed_cannot_be_raised_to(self):
        # A ramp position read from a damaged or future state file stays inside the
        # ceiling rather than being trusted.
        decision = self.decide(self.rich_facts(), ramp_index=10_000)
        self.assertLessEqual(decision.batch, pace.MAX_BATCH_CEILING)


class ViewerActivityTests(PaceTestCase):
    def test_a_lease_drops_the_supply_to_the_base_at_once(self):
        facts = self.rich_facts(snapshot=known_snapshot(playback_active_proxy=True))
        decision = self.decide_from(facts, ramp_index=4)
        self.assertEqual((decision.batch, decision.ramp_index), (20, 0))
        self.assertEqual(decision.reasons, ("viewer_activity",))

    def test_any_load_above_idle_does_too_and_says_which_it_was(self):
        for level, reason in ((1, "load_above_idle"), (2, "load_above_idle"),
                              (3, "load_above_idle")):
            facts = self.rich_facts(snapshot=known_snapshot(level=level))
            decision = self.decide_from(facts, ramp_index=4)
            self.assertEqual((decision.batch, decision.ramp_index, decision.level),
                             (20, 0, level), f"level {level}")
            self.assertEqual(decision.reasons, (reason,))

    def test_a_viewer_who_leaves_mid_spike_still_costs_the_ramp(self):
        # The lease is a proxy: as long as it reads active, the supply does not grow.
        facts = self.rich_facts(snapshot=known_snapshot(playback_active_proxy=True, level=2))
        self.assertEqual(self.decide_from(facts, ramp_index=4).reasons, ("viewer_activity",))

    def decide_from(self, facts, *, ramp_index):
        return pace.decide(self.settings(), facts, ramp_index=ramp_index,
                           last_raise_at=None, now=1000.0)


class DeferTests(PaceTestCase):
    """The profile yields to a standing defer; it never negotiates one of its own."""

    def test_a_deferred_group_drops_the_offer_and_restarts_the_ramp(self):
        facts = self.rich_facts(snapshot=known_snapshot(deferred_groups=["phash"]))
        decision = pace.decide(self.settings(), facts, ramp_index=4, last_raise_at=None,
                               now=1000.0)
        self.assertEqual((decision.batch, decision.ramp_index), (20, 0))
        self.assertEqual(decision.reasons, ("governor_deferred",))

    def test_a_defer_for_another_group_does_not_hold_the_pace(self):
        facts = self.rich_facts(snapshot=known_snapshot(deferred_groups=["artwork"]))
        decision = pace.decide(self.settings(), facts, ramp_index=1, last_raise_at=None,
                               now=1000.0)
        self.assertEqual(decision.reasons, ("ramp_up",))
        self.assertEqual((decision.batch, decision.ramp_index), (60, 2))

    def test_the_defer_is_read_and_not_spent(self):
        # ``should_defer`` burns the one "try anyway" claim per background_max_defer_seconds,
        # and the worker owns that spend. A supply decision reading the snapshot must leave
        # the counter alone, or a wider batch would quietly weaken the defer it obeys.
        governor = FakeGovernor(known_snapshot())
        conn = FakeConn(pending=100, avg_bytes=float(AVG_BYTES), avg_seconds=67.04)
        with patch("common.face_pace.remaining_daily_bytes", return_value=DAILY_BUDGET):
            decision = pace.decide_batch(conn, settings=self.settings(), governor=governor,
                                         clock=Clock(), state=None, persist=False)
        self.assertTrue(decision.governed)
        self.assertEqual(governor.defer_calls, [])
class LimitTests(PaceTestCase):
    def test_an_overloaded_queue_steps_back_instead_of_adding_to_it(self):
        facts = self.rich_facts(pending_jobs=pace.PaceSettings().queue_backlog_limit + 1)
        decision = pace.decide(self.settings(), facts, ramp_index=3, last_raise_at=None,
                               now=1000.0)
        self.assertEqual((decision.batch, decision.ramp_index), (60, 2))
        self.assertEqual(decision.reasons, ("queue_backlog",))

    def test_an_overloaded_queue_at_the_base_cannot_go_below_it(self):
        facts = self.rich_facts(pending_jobs=900_000)
        decision = pace.decide(self.settings(), facts, ramp_index=0, last_raise_at=None,
                               now=1000.0)
        self.assertEqual((decision.batch, decision.ramp_index), (20, 0))

    def test_a_backlog_that_has_been_worked_off_starts_the_ramp_again(self):
        facts = self.rich_facts(pending_jobs=10)
        decision = pace.decide(self.settings(), facts, ramp_index=3, last_raise_at=None,
                               now=1000.0)
        self.assertEqual((decision.batch, decision.ramp_index), (100, 4))

    def test_an_unreadable_queue_depth_is_not_a_licence_to_grow(self):
        # B3: an unknown backlog is not a reason to hold a climb that was earned while the
        # queue could still be counted. The offer returns to the base and the ramp restarts.
        facts = self.rich_facts(pending_jobs=None)
        decision = pace.decide(self.settings(), facts, ramp_index=2, last_raise_at=None,
                               now=1000.0)
        self.assertEqual((decision.batch, decision.ramp_index), (20, 0))
        self.assertEqual(decision.reasons, ("queue_depth_unknown",))

    def test_a_queue_depth_that_is_not_a_depth_is_the_same_unknown(self):
        for depth in (None, -1, -100_000, float("nan"), float("inf"), "lots", "", True,
                      object()):
            facts = self.rich_facts(pending_jobs=depth)
            decision = pace.decide(self.settings(), facts, ramp_index=4, last_raise_at=None,
                                   now=1000.0)
            self.assertEqual((decision.batch, decision.ramp_index), (20, 0),
                             f"pending_jobs={depth!r}")
            self.assertEqual(decision.reasons, ("queue_depth_unknown",),
                             f"pending_jobs={depth!r}")

    def test_a_full_ramp_falls_back_to_the_base_when_the_queue_goes_silent(self):
        # The reported reproduction: the ceiling was reached, then the database stopped
        # answering. 100 films must not stay on the table just because the ramp was high.
        for ramp in range(0, 12):
            facts = self.rich_facts(pending_jobs=None)
            decision = pace.decide(self.settings(), facts, ramp_index=ramp,
                                   last_raise_at=None, now=1000.0)
            self.assertEqual(decision.batch, pace.BASE_BATCH_DEFAULT, f"ramp={ramp}")
            self.assertEqual(decision.ramp_index, 0, f"ramp={ramp}")
            self.assertFalse(decision.raised)

    def test_an_unreadable_ledger_is_the_same_unknown_as_a_spent_day_is_not(self):
        for ledger in (None, float("nan"), float("inf"), "yesterday", object()):
            facts = self.rich_facts(remaining_daily_bytes=ledger)
            decision = pace.decide(self.settings(), facts, ramp_index=4, last_raise_at=None,
                                   now=1000.0)
            self.assertEqual((decision.batch, decision.ramp_index), (20, 0),
                             f"remaining={ledger!r}")
            self.assertEqual(decision.reasons, ("cost_unknown",), f"remaining={ledger!r}")

    def test_a_losing_state_still_walks_the_ramp_back_one_step_at_a_time(self):
        # Fail-closed for the *unknown*, not for a measured shortfall: an overlong queue or
        # a day that cannot pay one more step keeps the existing one-step-per-look retreat,
        # so the stricter limits are not replaced by an instant drop to the base.
        backlog = pace.decide(self.settings(), self.rich_facts(pending_jobs=900),
                              ramp_index=4, last_raise_at=None, now=1000.0)
        self.assertEqual((backlog.batch, backlog.ramp_index, backlog.reasons),
                         (80, 3, ("queue_backlog",)))
        tight = pace.decide(self.settings(), self.rich_facts(
            remaining_daily_bytes=int(AVG_BYTES * 33)), ramp_index=4, last_raise_at=None,
            now=1000.0)
        self.assertEqual(tight.ramp_index, 3)
        self.assertEqual(tight.reasons, ("transfer_budget", "budget_capped"))
        self.assertEqual(tight.offered, 29)          # one step back, then cut to what remains

    def test_the_batch_is_held_back_when_the_day_cannot_pay_for_it(self):
        # Remaining budget pays for 29 films with headroom; the candidate is 40.
        facts = self.rich_facts(remaining_daily_bytes=int(AVG_BYTES * 33))
        decision = pace.decide(self.settings(), facts, ramp_index=0, last_raise_at=None,
                               now=1000.0)
        self.assertEqual((decision.batch, decision.ramp_index), (20, 0))
        self.assertEqual(decision.reasons, ("transfer_budget",))

    def test_a_tight_budget_gives_a_step_back_and_asks_only_for_what_remains(self):
        # 33 films of allowance left, 10% headroom -> 29 payable; the candidate (100 at
        # index 4) is refused, one step is given back, and the offer itself is cut down to
        # what the day can still pay for rather than being offered blindly.
        facts = self.rich_facts(remaining_daily_bytes=int(AVG_BYTES * 33))
        decision = pace.decide(self.settings(), facts, ramp_index=3, last_raise_at=None,
                               now=1000.0)
        self.assertEqual((decision.offered, decision.ramp_index), (29, 2))
        self.assertEqual(decision.reasons, ("transfer_budget", "budget_capped"))

    def test_a_spent_day_walks_the_ramp_back_to_the_base(self):
        index, seen = 4, []
        for remaining in (int(AVG_BYTES * 30), int(AVG_BYTES * 10), -AVG_BYTES, 0):
            facts = self.rich_facts(remaining_daily_bytes=remaining)
            decision = pace.decide(self.settings(), facts, ramp_index=index,
                                   last_raise_at=None, now=1000.0)
            seen.append((decision.batch, decision.ramp_index))
            index = decision.ramp_index
        self.assertEqual([row[1] for row in seen], [3, 2, 1, 0])   # one step back per look
        self.assertEqual([row[0] for row in seen], sorted((row[0] for row in seen), reverse=True))
        self.assertLessEqual(seen[-1][0], 20)

    def test_the_day_is_never_asked_to_pay_for_more_than_it_has(self):
        # The ceiling of 100 is only ever offered while the standing allowance pays for
        # it, and an offer that no longer fits is cut to what does. The budget itself is
        # never raised here, only read: 30 GB at the measured per-film cost is 396 films.
        self.assertEqual(AFFORDABLE_FILMS, 396)
        facts = self.rich_facts(remaining_daily_bytes=DAILY_BUDGET)
        offered, index = 0, 0
        for _ in range(40):
            payable = max(0, int(facts.remaining_daily_bytes * 0.9)) // AVG_BYTES
            decision = pace.decide(self.settings(), facts, ramp_index=index,
                                   last_raise_at=None, now=1000.0)
            self.assertLessEqual(decision.batch, max(1, payable), str(facts))
            index = decision.ramp_index
            offered += decision.batch
            facts = pace.PaceFacts(snapshot=known_snapshot(), pending_jobs=100,
                                   avg_bytes_per_film=float(AVG_BYTES),
                                   remaining_daily_bytes=facts.remaining_daily_bytes
                                   - decision.batch * AVG_BYTES)
        self.assertLessEqual(offered, AFFORDABLE_FILMS + 40)   # one film per run is the floor

    def test_an_offer_the_day_cannot_pay_for_is_cut_rather_than_offered_anyway(self):
        facts = self.rich_facts(remaining_daily_bytes=int(AVG_BYTES * 25))
        decision = pace.decide(self.settings(), facts, ramp_index=4, last_raise_at=None,
                               now=1000.0)
        self.assertIn("budget_capped", decision.reasons)
        self.assertLessEqual(decision.offered, 22)
        self.assertEqual(decision.ramp_index, 3)

    def test_an_unmeasured_cost_returns_to_the_base_rather_than_guessing_one(self):
        for avg, remaining in ((None, DAILY_BUDGET), (float(AVG_BYTES), None),
                               (0.0, DAILY_BUDGET), (None, None), (-1.0, DAILY_BUDGET),
                               (float("nan"), DAILY_BUDGET), (float("inf"), DAILY_BUDGET),
                               ("75590000", DAILY_BUDGET), (float(AVG_BYTES), "unknown")):
            facts = self.rich_facts(avg_bytes_per_film=avg, remaining_daily_bytes=remaining)
            decision = pace.decide(self.settings(), facts, ramp_index=2, last_raise_at=None,
                                   now=1000.0)
            self.assertEqual(decision.reasons, ("cost_unknown",), f"cost={avg}")
            self.assertEqual((decision.batch, decision.ramp_index), (20, 0),
                             f"cost={avg} remaining={remaining}")

    def test_a_full_ramp_falls_back_to_the_base_when_the_cost_stops_being_measured(self):
        # The other half of the reported reproduction: ramped to the ceiling, then the
        # per-film cost could no longer be read. The answer is the base, not 100.
        for avg in (None, float("nan"), 0.0, -1.0, "lots"):
            facts = self.rich_facts(avg_bytes_per_film=avg)
            decision = pace.decide(self.settings(), facts, ramp_index=4,
                                   last_raise_at=None, now=1000.0)
            self.assertEqual((decision.batch, decision.ramp_index), (20, 0), f"cost={avg!r}")

    def test_an_unusable_cost_never_reaches_the_arithmetic_of_a_cap(self):
        # A cap that divides by an unusable cost is how a pacing bug becomes a crash in a
        # cron run, so the guard belongs to the cap as much as to the ramp.
        for avg, remaining in ((float("nan"), DAILY_BUDGET), (float("inf"), DAILY_BUDGET),
                               ("lots", DAILY_BUDGET), (float(AVG_BYTES), float("nan")),
                               (None, None)):
            offered, reason = pace._budget_cap(self.settings(), self.rich_facts(
                avg_bytes_per_film=avg, remaining_daily_bytes=remaining), 100)
            self.assertEqual((offered, reason), (100, ""), f"cost={avg!r} remaining={remaining!r}")
            decision = pace.decide(self.settings(), self.rich_facts(
                avg_bytes_per_film=avg, remaining_daily_bytes=remaining), ramp_index=4,
                last_raise_at=None, now=1000.0)
            self.assertEqual(decision.batch, 20, f"cost={avg!r} remaining={remaining!r}")
            self.assertEqual(decision.ramp_index, 0, f"cost={avg!r} remaining={remaining!r}")

    def test_the_headroom_is_spent_before_the_budget_is(self):
        facts = self.rich_facts(remaining_daily_bytes=int(AVG_BYTES * 44))
        tight = pace.decide(self.settings(budget_headroom=0.10), facts, ramp_index=0,
                            last_raise_at=None, now=1000.0)
        loose = pace.decide(self.settings(budget_headroom=0.0), facts, ramp_index=0,
                            last_raise_at=None, now=1000.0)
        self.assertEqual(tight.batch, 20)
        self.assertEqual(loose.batch, 40)

    def test_no_offer_is_ever_larger_than_the_ceiling_allows(self):
        for index in range(0, 200):
            batch = pace._batch_for(self.settings(), index)
            self.assertTrue(pace.MIN_BATCH <= batch <= pace.MAX_BATCH_CEILING)


class ResumeTests(PaceTestCase):
    """A lost state costs the climb; a recovered state has to be able to earn it back."""

    def test_the_ramp_resumes_from_the_base_once_the_state_is_known_again(self):
        settings = self.settings()
        silent = pace.decide(settings, self.rich_facts(pending_jobs=None), ramp_index=4,
                             last_raise_at=None, now=1000.0)
        self.assertEqual((silent.batch, silent.ramp_index), (20, 0))
        seen, index, now = [], silent.ramp_index, 1000.0
        for _ in range(5):
            now += settings.raise_after_seconds
            decision = pace.decide(settings, self.rich_facts(), ramp_index=index,
                                   last_raise_at=None, now=now)
            seen.append((decision.batch, decision.ramp_index))
            index = decision.ramp_index
        self.assertEqual(seen, [(40, 1), (60, 2), (80, 3), (100, 4), (100, 5)])
        self.assertTrue(all(row[0] <= pace.MAX_BATCH_CEILING for row in seen))

    def test_a_resumed_ramp_still_waits_out_the_dwell_between_steps(self):
        facts = self.rich_facts()
        first = pace.decide(self.settings(), facts, ramp_index=0, last_raise_at=None,
                            now=1000.0)
        self.assertEqual((first.batch, first.ramp_index), (40, 1))
        held = pace.decide(self.settings(), facts, ramp_index=first.ramp_index,
                           last_raise_at=1000.0, now=1000.0 + 899.0)
        self.assertEqual((held.batch, held.ramp_index, held.reasons), (40, 1, ("dwell",)))
        after = pace.decide(self.settings(), facts, ramp_index=held.ramp_index,
                            last_raise_at=1000.0, now=1000.0 + 900.0)
        self.assertEqual((after.batch, after.ramp_index), (60, 2))

    def test_an_unknown_cost_costs_the_climb_and_a_measured_one_buys_it_back(self):
        settings = self.settings()
        unmeasured = pace.decide(settings, self.rich_facts(avg_bytes_per_film=None),
                                 ramp_index=3, last_raise_at=None, now=1000.0)
        self.assertEqual((unmeasured.batch, unmeasured.ramp_index), (20, 0))
        measured = pace.decide(settings, self.rich_facts(), ramp_index=unmeasured.ramp_index,
                               last_raise_at=None, now=2000.0)
        self.assertEqual((measured.batch, measured.ramp_index), (40, 1))


class StateFileTests(PaceTestCase):
    def test_the_ramp_position_survives_a_restart(self):
        self.assertTrue(pace.write_state(self.state_path, 3, 1234.5))
        self.assertEqual(pace.read_state(self.state_path),
                         {"version": pace.STATE_VERSION, "ramp_index": 3,
                          "last_raise_at": 1234.5})

    def test_a_missing_file_is_a_fresh_ramp_not_a_failure(self):
        self.assertEqual(pace.read_state(self.state_path),
                         {"version": pace.STATE_VERSION, "ramp_index": 0, "last_raise_at": None})

    def test_a_damaged_file_cannot_launch_a_batch(self):
        for payload in ("", "not json", "[]", "{}", '{"ramp_index": "banana"}',
                        '{"ramp_index": 10, "last_raise_at": "yesterday"}',
                        '{"ramp_index": -5}'):
            Path(self.state_path).write_text(payload)
            state = pace.read_state(self.state_path)
            self.assertGreaterEqual(state["ramp_index"], 0)
            self.assertLessEqual(state["ramp_index"], pace.MAX_RAMP_INDEX)
            self.assertTrue(state["last_raise_at"] is None or isinstance(
                state["last_raise_at"], float))

    def test_a_write_that_cannot_land_costs_the_ramp_but_never_the_batch(self):
        blocked = str(Path(self.tmp.name) / "nope" / "state.json")
        with patch("common.face_pace.LOGGER") as logger:
            with patch("os.makedirs", side_effect=OSError("read-only filesystem")):
                self.assertFalse(pace.write_state(blocked, 2, 1.0))
            logger.warning.assert_called_once()
        # and the decision itself was already made before the write was attempted
        decision = pace.decide(self.settings(), self.rich_facts(), ramp_index=2,
                               last_raise_at=None, now=1000.0)
        self.assertEqual(decision.batch, 80)

    def test_the_state_is_written_atomically_and_leaves_no_temp_files(self):
        pace.write_state(self.state_path, 1, 10.0)
        pace.write_state(self.state_path, 2, 20.0)
        entries = sorted(p.name for p in Path(self.tmp.name).iterdir())
        self.assertEqual(entries, ["face-pace-state.json"])

    def test_a_state_that_cannot_be_read_starts_the_ramp_over(self):
        Path(self.state_path).write_text("{ broken")
        with patch("common.face_pace.remaining_daily_bytes", return_value=DAILY_BUDGET):
            decision = pace.decide_batch(
                FakeConn(pending=100, avg_bytes=float(AVG_BYTES), avg_seconds=67.0),
                settings=self.settings(), governor=FakeGovernor(known_snapshot()),
                clock=Clock(), state=None, persist=False)
        self.assertEqual(decision.batch, 40)   # one honest step, not whatever it was told

    def test_a_silent_queue_persists_the_reset_so_a_restart_cannot_restore_the_climb(self):
        # The fallback has to survive the process that noticed it: a cron run after the
        # outage must not read a ramp the outage had already given back.
        Path(self.state_path).write_text(json.dumps(
            {"version": pace.STATE_VERSION, "ramp_index": 4, "last_raise_at": None}))
        with patch("common.face_pace.remaining_daily_bytes", return_value=DAILY_BUDGET):
            decision = pace.decide_batch(
                FakeConn(fails=True), settings=self.settings(),
                governor=FakeGovernor(known_snapshot()), clock=Clock(), state=None,
                persist=True)
        self.assertEqual((decision.batch, decision.ramp_index), (20, 0))
        self.assertEqual(decision.reasons, ("queue_depth_unknown",))
        self.assertEqual(json.loads(Path(self.state_path).read_text())["ramp_index"], 0)


class DecideBatchTests(PaceTestCase):
    def run_batch(self, *, snapshot=None, pending=100, avg_bytes=float(AVG_BYTES),
                  remaining=DAILY_BUDGET, conn=None, governor=None, settings=None,
                  state=None, clock=None, persist=True, base_batch=None, db_fails=False):
        conn = conn or FakeConn(pending=pending, avg_bytes=avg_bytes,
                                avg_seconds=67.0, fails=db_fails)
        governor = governor if governor is not None else FakeGovernor(
            known_snapshot() if snapshot is None else snapshot)
        with patch("common.face_pace.remaining_daily_bytes",
                   return_value=remaining if not db_fails else None):
            return pace.decide_batch(conn,
                                     base_batch=base_batch,
                                     settings=settings or self.settings(),
                                     governor=governor,
                                     clock=clock or Clock(),
                                     state={"ramp_index": 0, "last_raise_at": None}
                                     if state is None else state,
                                     persist=persist)

    def test_a_disabled_profile_returns_exactly_the_standing_batch(self):
        decision = self.run_batch(settings=self.settings(enabled=False), base_batch=20)
        self.assertEqual((decision.batch, decision.raised, decision.governed), (20, False, False))
        self.assertEqual(decision.reasons, ("profile_off",))
        self.assertFalse(Path(self.state_path).exists())   # no side effects at all

    def test_the_profile_off_path_never_asks_the_ladder(self):
        governor = FakeGovernor(None, raises=True)
        decision = self.run_batch(settings=self.settings(enabled=False), governor=governor,
                                  conn=FakeConn(pending=None, avg_bytes=None))
        self.assertEqual(decision.batch, 20)
        self.assertEqual(governor.batch_calls, [])
        self.assertEqual(decision.telemetry, "not-consulted")

    def test_the_disk_floor_refuses_the_batch_with_the_profile_off(self) -> None:
        # The deployed stack runs the profile off, so this is the shape the gate is for:
        # a caller that scales on batch_for must not cross the floor one film at a time.
        governor = FakeGovernor(known_snapshot(), blocked=True)
        decision = self.run_batch(settings=self.settings(enabled=False), governor=governor,
                                  base_batch=20, conn=FakeConn(pending=None, avg_bytes=None))
        self.assertEqual(decision.batch, 0)
        self.assertEqual(decision.offered, 0)
        self.assertEqual(decision.reasons, ("profile_off", pace.DISK_FLOOR_REASON))
        self.assertEqual(governor.batch_calls, [],
                         "the CPU/memory ladder stays the profile's own business")
        self.assertFalse(Path(self.state_path).exists(),
                         "a refused pass must not move the ramp or leave state behind")

    def test_a_clear_floor_leaves_the_operator_number_alone(self) -> None:
        governor = FakeGovernor(known_snapshot(), blocked=False)
        decision = self.run_batch(settings=self.settings(enabled=False), governor=governor,
                                  base_batch=5000, conn=FakeConn(pending=None, avg_bytes=None))
        self.assertEqual((decision.batch, decision.offered), (5000, 5000))
        self.assertEqual(decision.reasons, ("profile_off",))

    def test_a_floor_that_cannot_be_answered_never_stops_the_run(self) -> None:
        # Fail-open, like the governor itself: a missing measurement is not a full disk,
        # and a gate nobody can read must not become a nightly batch that silently dies.
        silent = FakeGovernor(known_snapshot(), floor_answers=False)
        with patch("common.face_pace.LOGGER") as logger:
            decision = self.run_batch(settings=self.settings(enabled=False), governor=silent,
                                      base_batch=20, conn=FakeConn(pending=None, avg_bytes=None))
        self.assertEqual(decision.batch, 20)
        logger.warning.assert_called()

        class NoFloor:
            """An older or narrower governor: the method simply is not there."""

            def batch_size(self, requested: int) -> int:
                return int(requested)

        decision = self.run_batch(settings=self.settings(enabled=False), governor=NoFloor(),
                                  base_batch=20, conn=FakeConn(pending=None, avg_bytes=None))
        self.assertEqual(decision.batch, 20)

    def test_the_base_of_the_schedule_is_a_floor_not_a_cap(self):
        decision = self.run_batch(base_batch=40)
        self.assertGreaterEqual(decision.batch, 40)
        self.assertEqual(decision.offered, 60)

    def test_the_governor_ladder_is_applied_last(self):
        for level, expected in ((0, 40), (1, 10), (2, 5), (3, 1)):
            decision = self.run_batch(snapshot=known_snapshot(level=level), state=None)
            self.assertEqual(decision.offered, 20 if level else 40, f"level {level}")
            self.assertEqual(decision.batch, expected, f"level {level}")

    def test_a_ladder_zero_says_which_gate_refused_the_pass(self):
        # An enabled profile scales through batch_size, so the floor arrives as a zero and
        # nothing else. Without a reason it reads as a ramp that had nothing to offer.
        governor = FakeGovernor(known_snapshot(), blocked=True)
        decision = self.run_batch(governor=governor, state={"ramp_index": 4,
                                                            "last_raise_at": None})
        self.assertEqual(decision.batch, 0)
        self.assertIn(pace.DISK_FLOOR_REASON, decision.reasons)
        self.assertGreaterEqual(decision.offered, 1,
                                "the ramp's own offer is reported, the floor only refuses it")

    def test_a_cocked_ramp_at_a_loaded_host_offers_no_more_than_the_ladder_allows(self):
        decision = self.run_batch(snapshot=known_snapshot(level=1),
                                  state={"ramp_index": 4, "last_raise_at": None})
        self.assertEqual((decision.offered, decision.batch), (20, 10))
        self.assertEqual(decision.ramp_index, 0)

    def test_the_database_being_unreachable_holds_the_base(self):
        decision = self.run_batch(db_fails=True, snapshot=known_snapshot())
        self.assertEqual(decision.reasons, ("queue_depth_unknown",))
        self.assertEqual(decision.batch, 20)

    def test_a_governor_that_explodes_holds_the_base(self):
        conn = FakeConn(pending=100, avg_bytes=float(AVG_BYTES))
        decision = self.run_batch(governor=FakeGovernor(None, raises=True), conn=conn)
        self.assertEqual(decision.reasons, ("telemetry_unknown",))
        self.assertEqual(decision.batch, 20)

    def test_the_ramp_position_is_persisted_only_for_a_governed_decision(self):
        self.run_batch(state={"ramp_index": 0, "last_raise_at": None})
        self.assertEqual(json.loads(Path(self.state_path).read_text())["ramp_index"], 1)
        self.run_batch(settings=self.settings(enabled=False), persist=True,
                       state={"ramp_index": 0, "last_raise_at": None})
        self.assertEqual(json.loads(Path(self.state_path).read_text())["ramp_index"], 1)

    def test_describe_reports_the_decision_without_touching_the_state(self):
        with patch("common.face_pace.remaining_daily_bytes", return_value=DAILY_BUDGET):
            report = pace.describe(FakeConn(pending=100, avg_bytes=float(AVG_BYTES),
                                            avg_seconds=67.0),
                                   settings=self.settings(),
                                   governor=FakeGovernor(known_snapshot()),
                                   state={"ramp_index": 0, "last_raise_at": None},
                                   clock=Clock())
        self.assertEqual(sorted(report), ["batch", "governed", "level", "offered", "raised",
                                          "ramp_index", "reasons", "telemetry"])
        self.assertFalse(Path(self.state_path).exists())



class GovernorCouplingTests(PaceTestCase):
    """The real governor, not a mirror of it: the profile must follow its levels."""

    def setUp(self) -> None:
        super().setUp()
        from common.adaptive_throttle import AdaptiveResourceGovernor, GovernorSettings
        self.governor_class = AdaptiveResourceGovernor
        self.settings_class = GovernorSettings
        self.clock = Clock()
        self.active = False
        self.cpu = 0.05
        self.memory = 0.2
        cpu_patch = patch("common.adaptive_throttle.cpu_utilization",
                         side_effect=lambda _before, _after, cpu_count: (
                             self.cpu, "fake-shared"))
        memory_patch = patch("common.adaptive_throttle.memory_utilization",
                            side_effect=lambda _snapshot: self.memory)
        cpu_patch.start()
        memory_patch.start()
        self.addCleanup(cpu_patch.stop)
        self.addCleanup(memory_patch.stop)

    def governor(self, **overrides):
        values = {"cpu_high": 0.80, "cpu_low": 0.50, "memory_high": 0.80,
                  "memory_low": 0.50, "high_dwell_seconds": 10.0,
                  "resume_stable_seconds": 30.0, "sample_seconds": 1.0}
        values.update(overrides)
        sampler = SimpleNamespace(cpu_count=1, sample=lambda: SimpleNamespace(
            cpu=self.cpu, memory=self.memory, cgroup_source="fake-shared"))
        governor = self.governor_class(playback_active=lambda: self.active, sampler=sampler,
                                       settings=self.settings_class(**values), clock=self.clock)
        governor.snapshot()               # the first sample only sets a baseline
        self.clock.advance(values["sample_seconds"])
        return governor

    def decide(self, governor, *, state=None):
        conn = FakeConn(pending=100, avg_bytes=float(AVG_BYTES), avg_seconds=67.0)
        with patch("common.face_pace.remaining_daily_bytes", return_value=DAILY_BUDGET):
            return pace.decide_batch(conn, settings=self.settings(), governor=governor,
                                    clock=self.clock, persist=False,
                                    state=state or {"ramp_index": 0, "last_raise_at": None})

    def test_a_viewer_makes_the_offer_smaller_than_the_standing_batch(self):
        self.active = True
        decision = self.decide(self.governor())
        self.assertEqual(decision.offered, 20)          # the ramp contracts to the base
        self.assertEqual(decision.batch, 10)            # the governor halves it again
        self.assertEqual(decision.reasons, ("viewer_activity",))

    def test_a_loaded_container_goes_to_the_floor_of_the_ladder(self):
        self.cpu = 0.97
        governor = self.governor()
        decision = self.decide(governor, state={"ramp_index": 4, "last_raise_at": None})
        self.assertEqual(decision.level, 3)
        self.assertEqual((decision.offered, decision.batch), (20, 1))

    def test_recovery_is_stepwise_and_only_ends_at_idle(self):
        self.cpu = 0.90
        governor = self.governor()
        governor.snapshot()                             # the spike is first seen here
        self.clock.advance(20.0)                        # and it has not gone away
        self.assertEqual(governor.snapshot()["level"], 2)
        self.cpu = 0.05
        seen = []
        for _ in range(40):
            self.clock.advance(5.0)
            seen.append((governor.snapshot()["level"], self.decide(governor).batch))
        levels = [level for level, _ in seen]
        self.assertTrue(all(abs(b - a) <= 1 for a, b in zip(levels, levels[1:])), levels)
        self.assertEqual(levels[-1], 0)                 # and it walks back down, step by step
        ladder = {1: 10, 2: 5, 3: 1}
        for level, batch in seen:
            if level:
                self.assertEqual(batch, ladder[level], f"level {level}")
        idle = [batch for level, batch in seen if level == 0]
        self.assertTrue(idle)
        self.assertEqual(idle[0], 40)                   # the first idle look takes the step


class DiskFloorCouplingTests(PaceTestCase):
    """The real governor under a real floor, with the profile off: the deployed shape.

    rollguard 6.1: with FACE_PACE_ENABLED absent the batch came from ``standing_decision``
    untouched, so the headline of the disk fix never reached the pHash scan or the nightly
    face pass. These run the actual ``AdaptiveResourceGovernor`` and only replace statvfs.
    """

    GIB = 1024 ** 3

    def setUp(self) -> None:
        super().setUp()
        from common.adaptive_throttle import AdaptiveResourceGovernor, GovernorSettings
        from common.resource_metrics import FilesystemUsage
        self.filesystem_usage = FilesystemUsage
        self.governor_class = AdaptiveResourceGovernor
        self.settings_class = GovernorSettings
        self.clock = Clock()
        self.space = 117 * self.GIB
        for name in ("BACKGROUND_DISK_MIN_FREE_BYTES", "BACKGROUND_DISK_MIN_FREE_INODES",
                     "BACKGROUND_DISK_RESUME_MARGIN_BYTES", "BACKGROUND_DISK_PATHS",
                     "BACKGROUND_DISK_SAMPLE_SECONDS"):
            os.environ.pop(name, None)
        os.environ["BACKGROUND_DISK_MIN_FREE_BYTES"] = str(40 * self.GIB)
        os.environ["BACKGROUND_DISK_PATHS"] = "/data"
        cpu = patch("common.adaptive_throttle.cpu_utilization",
                    side_effect=lambda _before, _after, cpu_count: (0.05, "fake-shared"))
        memory = patch("common.adaptive_throttle.memory_utilization",
                       side_effect=lambda _snapshot: 0.2)
        cpu.start()
        memory.start()
        self.addCleanup(cpu.stop)
        self.addCleanup(memory.stop)

    def governor(self):
        sampler = SimpleNamespace(cpu_count=1, sample=lambda: SimpleNamespace(
            cpu=0.05, memory=0.10, cgroup_source="fake-shared"))
        readings = []

        def probe(path):
            reading = self.filesystem_usage(
                path, available_bytes=self.space, total_bytes=486 * self.GIB,
                free_inodes=15_000_000, total_inodes=30_000_000, fs_id=7)
            readings.append(reading)
            return reading

        governor = self.governor_class(
            playback_active=lambda: False, sampler=sampler,
            settings=self.settings_class(cpu_high=0.80, cpu_low=0.50, memory_high=0.80,
                                         memory_low=0.50, high_dwell_seconds=10.0,
                                         resume_stable_seconds=5.0, max_defer_seconds=100.0,
                                         sample_seconds=1.0),
            clock=self.clock, logger=SimpleNamespace(warning=lambda *a: None,
                                                     info=lambda *a: None),
            disk_probe=probe)
        governor.readings = readings
        return governor

    def test_the_floor_stops_the_supply_with_the_profile_off(self):
        self.space = 30 * self.GIB
        governor = self.governor()
        self.assertTrue(governor.new_background_blocked(),
                        "the scenario must really be under the floor")
        decision = pace.decide_batch(FakeConn(pending=None, avg_bytes=None),
                                     base_batch=20, settings=self.settings(enabled=False),
                                     governor=governor, clock=self.clock, persist=False)
        self.assertEqual(decision.batch, 0)
        self.assertEqual(decision.reasons, ("profile_off", pace.DISK_FLOOR_REASON))
        self.assertGreaterEqual(len(governor.readings), 1, "the floor was actually measured")

    def test_a_roomy_volume_leaves_the_standing_batch_exactly_as_configured(self):
        for base in (20, 5000):
            with self.subTest(base_batch=base):
                governor = self.governor()
                # Not a fail-open: the reading is measured and the answer is "clear", so a
                # batch that survives here survives because the floor said so.
                self.assertEqual(governor.disk_headroom()["reason"], "ok")
                self.assertFalse(governor.new_background_blocked())
                decision = pace.decide_batch(FakeConn(pending=None, avg_bytes=None),
                                             base_batch=base,
                                             settings=self.settings(enabled=False),
                                             governor=governor, clock=self.clock,
                                             persist=False)
                self.assertEqual(decision.batch, base)
                self.assertEqual(decision.reasons, ("profile_off",))

    def test_the_refusal_lifts_on_its_own_once_the_space_returns(self):
        # Automatic resumption, no operator step and no restart: the next cadence sample
        # is the whole recovery, and the same number comes back.
        self.space = 30 * self.GIB
        governor = self.governor()
        held = pace.decide_batch(FakeConn(pending=None, avg_bytes=None), base_batch=20,
                                 settings=self.settings(enabled=False), governor=governor,
                                 clock=self.clock, persist=False)
        self.assertEqual(held.batch, 0)
        self.space = 60 * self.GIB                     # above floor + resume margin
        self.clock.advance(61.0)                       # one disk cadence later
        lifted = pace.decide_batch(FakeConn(pending=None, avg_bytes=None), base_batch=20,
                                   settings=self.settings(enabled=False), governor=governor,
                                   clock=self.clock, persist=False)
        self.assertEqual((lifted.batch, lifted.reasons), (20, ("profile_off",)))
        self.assertEqual(lifted.reasons.count(pace.DISK_FLOOR_REASON), 0)


class Supply:
    """The films a run may ask for, with the queue's own rule: never offer the same one twice."""

    def __init__(self, films: int):
        self.available = [f"synthetic:film:{index}" for index in range(films)]
        self.queued: list[str] = []
        self.done: list[str] = []
        self.offered_total = 0

    def offer(self, batch: int) -> int:
        taken = self.available[:max(0, int(batch))]
        self.available = self.available[len(taken):]
        self.queued.extend(taken)
        self.offered_total += len(taken)
        return len(taken)

    def drain(self, films: float) -> int:
        moved = min(int(films), len(self.queued))
        self.done.extend(self.queued[:moved])
        self.queued = self.queued[moved:]
        return moved

    @property
    def pending(self) -> int:
        return len(self.queued)

    def assert_no_duplicates(self):
        # A film leaves the pool the moment it is offered, so no later run can be handed the
        # same film again. This is the "no duplicates" promise, stated without a TestCase:
        # the supply object is the only witness that each film moved exactly once.
        seen = self.queued + self.done
        if len(seen) != len(set(seen)) or len(seen) != self.offered_total:
            raise AssertionError(f"a film was offered twice: {len(seen)} placed, "
                                 f"{self.offered_total} offered")


DAY_START = 1_700_000_000.0
OTHER_TRAFFIC_BYTES = 2_000_000_000      # the rest of the day shares the same ledger


def _cron_moment(index: int) -> float:
    """Wall time of the index-th dispatch of ``0 6-20 * * *``."""
    return DAY_START + CRON_HOURS[index] * CRON_GAP_SECONDS


class DaySimulationTests(PaceTestCase):
    """One day of the real cron shape: 15 dispatches, viewers, failures and limits.

    Simulation, not measurement. The rules are ``face_pace``'s; the only borrowed
    figures are the measured cost of one fingerprint (67.04 s, 75.59 MB) and the
    standing 30 GB/day allowance. ``raport-pace-822.md`` keeps the two apart.
    """

    PHASH_SECONDS_PER_FILM = 67.04
    DRAIN_FACTOR = {0: 1.0, 1: 0.5, 2: 0.25, 3: 0.0}

    def stage(self, event: str, supply: Supply, *, duty: float, fixed_budget=None):
        conn = FakeConn(pending=supply.pending, avg_bytes=float(AVG_BYTES), avg_seconds=67.0)
        snapshot = known_snapshot()
        if fixed_budget is not None:
            remaining = int(fixed_budget)
        else:
            # The ledger charges bytes actually read, which is what finished films cost -
            # an offer that never reached a worker has spent nothing.
            spent = (len(supply.done) + int(supply.pending * duty)) * AVG_BYTES
            remaining = DAILY_BUDGET - OTHER_TRAFFIC_BYTES - int(spent)
        if event == "viewer":
            snapshot = known_snapshot(playback_active_proxy=True, level=1)
        elif event == "busy":
            snapshot = known_snapshot(level=2)
        elif event == "recovering":
            snapshot = known_snapshot(level=1)
        elif event == "empty":
            conn = FakeConn(pending=0, avg_bytes=float(AVG_BYTES), avg_seconds=67.0)
        elif event == "db_down":
            conn = FakeConn(fails=True)
        elif event == "broken_governor":
            return FakeGovernor(None, raises=True), conn, remaining
        elif event == "budget_tight":
            remaining = int(AVG_BYTES * 33)
        elif event == "overload":
            conn = FakeConn(pending=1200, avg_bytes=float(AVG_BYTES), avg_seconds=67.0)
        return FakeGovernor(snapshot), conn, remaining

    def simulate(self, events, *, films=5000, settings=None, duty=1.0, fixed_budget=None,
                 drain=True):
        clock = Clock()
        supply = Supply(films)
        settings = settings or self.settings()
        rows = []
        for index, event in enumerate(events):
            clock.now = _cron_moment(index)
            governor, conn, remaining = self.stage(event, supply, duty=duty,
                                                   fixed_budget=fixed_budget)
            with patch("common.face_pace.remaining_daily_bytes", return_value=remaining):
                decision = pace.decide_batch(conn, settings=settings, governor=governor,
                                             clock=clock, state=None, persist=True)
            took = supply.offer(decision.batch)
            drained = 0
            if drain:
                gated = event == "viewer"
                factor = 0.0 if gated else self.DRAIN_FACTOR.get(int(decision.level), 0.0)
                drained = supply.drain(CRON_GAP_SECONDS * factor * duty
                                       / self.PHASH_SECONDS_PER_FILM)
            rows.append({"event": event, "batch": decision.batch, "offered": decision.offered,
                         "took": took, "ramp": decision.ramp_index, "pending": supply.pending,
                         "drained": drained, "reasons": decision.reasons,
                         "remaining": remaining})
        return rows, supply

    SCRIPT = ["idle", "idle", "idle", "viewer", "viewer", "busy", "recovering", "idle",
              "empty", "db_down", "broken_governor", "budget_tight", "overload", "idle",
              "idle"]
    RICH = 10_000_000_000_000        # an allowance this sim is not meant to run out of

    def test_the_scripted_day_offers_exactly_the_scripted_supply(self):
        rows, supply = self.simulate(self.SCRIPT, fixed_budget=self.RICH)
        #             ramp up          viewers  load   recovery        ramp again  no queue
        self.assertEqual([row["batch"] for row in rows],
                         [40, 60, 80, 10, 10, 5, 10, 40, 60, 20, 20, 20, 20, 40, 60])
        self.assertEqual([row["ramp"] for row in rows],
                         [1, 2, 3, 0, 0, 0, 0, 1, 2, 0, 0, 0, 0, 1, 2])
        self.assertEqual(supply.offered_total, sum(row["batch"] for row in rows))
        supply.assert_no_duplicates()

    def test_the_scripted_day_names_why_each_step_happened(self):
        rows, _ = self.simulate(self.SCRIPT, fixed_budget=self.RICH)
        self.assertEqual([row["reasons"] for row in rows],
                         [("ramp_up",), ("ramp_up",), ("ramp_up",), ("viewer_activity",),
                          ("viewer_activity",), ("load_above_idle",), ("load_above_idle",),
                          ("ramp_up",), ("ramp_up",), ("queue_depth_unknown",),
                          ("telemetry_unknown",), ("transfer_budget",), ("queue_backlog",),
                          ("ramp_up",), ("ramp_up",)])

    def test_a_queue_that_cannot_be_counted_falls_back_to_the_base_and_climbs_again(self):
        # The db_down run: an outage is not permission to keep the climb the day had earned
        # before it, and it is not a reason to stall either - the next honest run starts the
        # ramp over from the standing base.
        rows, _ = self.simulate(self.SCRIPT, fixed_budget=self.RICH)
        outage, resumed = rows[9], rows[13]
        self.assertEqual((outage["event"], outage["batch"], outage["ramp"]),
                         ("db_down", 20, 0))
        self.assertEqual(outage["reasons"], ("queue_depth_unknown",))
        self.assertGreater(resumed["batch"], outage["batch"])
        self.assertEqual((resumed["event"], resumed["batch"], resumed["ramp"]),
                         ("idle", 40, 1))

    def test_a_silent_stretch_gives_the_whole_climb_back_then_earns_it_again(self):
        rows, supply = self.simulate(["idle", "idle", "idle", "db_down", "idle", "idle"],
                                     fixed_budget=self.RICH)
        self.assertEqual([row["batch"] for row in rows], [40, 60, 80, 20, 40, 60])
        self.assertEqual([row["ramp"] for row in rows], [1, 2, 3, 0, 1, 2])
        self.assertLessEqual(max(row["batch"] for row in rows), pace.MAX_BATCH_CEILING)
        supply.assert_no_duplicates()

    def test_no_cron_run_is_ever_offered_more_than_the_ceiling(self):
        rows, _ = self.simulate(["idle"] * len(CRON_HOURS), fixed_budget=self.RICH)
        self.assertTrue(all(1 <= row["batch"] <= pace.MAX_BATCH_CEILING for row in rows))
        self.assertEqual([row["batch"] for row in rows][:4], [40, 60, 80, 100])
        self.assertEqual(max(row["batch"] for row in rows), pace.MAX_BATCH_CEILING)

    def test_the_ramp_never_takes_two_steps_inside_the_dwell(self):
        rows, _ = self.simulate(["idle"] * len(CRON_HOURS), fixed_budget=self.RICH)
        raised = [_cron_moment(index) for index, row in enumerate(rows)
                  if "ramp_up" in row["reasons"]]
        self.assertTrue(raised)
        self.assertTrue(all(b - a >= 900.0 for a, b in zip(raised, raised[1:])), raised)

    def test_the_same_day_without_the_profile_is_the_standing_three_hundred_films(self):
        rows, supply = self.simulate(["idle"] * len(CRON_HOURS), fixed_budget=self.RICH,
                                     settings=self.settings(enabled=False))
        self.assertEqual({row["batch"] for row in rows}, {20})
        self.assertEqual(supply.offered_total, 20 * len(CRON_HOURS))   # the documented ceiling
        self.assertEqual([row["ramp"] for row in rows], [0] * len(CRON_HOURS))
        self.assertEqual([row["offered"] for row in rows], [20] * len(CRON_HOURS))

    def test_a_day_of_viewers_never_offers_more_than_the_base(self):
        rows, _ = self.simulate(["viewer"] * len(CRON_HOURS), fixed_budget=self.RICH)
        self.assertTrue(all(row["offered"] == 20 for row in rows), rows)
        self.assertTrue(all(row["batch"] <= 20 for row in rows), rows)
        self.assertTrue(all(row["batch"] >= pace.MIN_BATCH for row in rows), rows)

    def test_an_empty_library_caps_the_supply_and_still_paces(self):
        rows, supply = self.simulate(["idle"] * len(CRON_HOURS), films=25,
                                     fixed_budget=self.RICH)
        self.assertEqual(supply.offered_total, 25)      # the library, not the batch, is the cap
        self.assertEqual(sum(row["took"] for row in rows), 25)
        self.assertGreater(rows[1]["batch"], rows[0]["batch"])   # the pace did not stall
        supply.assert_no_duplicates()

    def test_a_day_of_failures_never_asks_for_more_than_the_base(self):
        events = (["db_down", "broken_governor", "overload"] * 5)[:len(CRON_HOURS)]
        rows, supply = self.simulate(events, fixed_budget=self.RICH)
        self.assertTrue(all(row["batch"] <= 20 for row in rows), rows)
        self.assertEqual(supply.offered_total, sum(row["took"] for row in rows))
        supply.assert_no_duplicates()

    def test_the_allowance_running_out_walks_the_supply_down(self):
        # A real 30 GB day at the measured 75.59 MB per film: about four hundred films,
        # and the offer follows the allowance down instead of riding the ramp blind.
        rows, supply = self.simulate(["idle"] * len(CRON_HOURS))
        self.assertEqual([row["batch"] for row in rows],
                         [40, 60, 80, 100, 80, 9] + [1] * (len(CRON_HOURS) - 6))
        self.assertEqual(supply.offered_total, 378)
        self.assertLessEqual(supply.offered_total, AFFORDABLE_FILMS)
        self.assertEqual(rows[-1]["ramp"], 0)
        self.assertIn("transfer_budget", [r for row in rows for r in row["reasons"]])
        # the allowance is read, never raised
        self.assertTrue(all(row["remaining"] <= DAILY_BUDGET for row in rows))

    def test_a_gated_worker_walks_the_supply_back_to_the_base_rather_than_flooding_the_queue(
            self):
        # The measured reality of raport-queue-2612: the worker was busy ~4% of the time.
        rows, supply = self.simulate(["idle"] * len(CRON_HOURS), duty=0.05,
                                     fixed_budget=20_000_000_000)
        reasons = [reason for row in rows for reason in row["reasons"]]
        self.assertIn("queue_backlog", reasons)
        first = next(index for index, row in enumerate(rows)
                     if "queue_backlog" in row["reasons"])
        after = [row["batch"] for row in rows[first:]]
        self.assertTrue(all(b <= a for a, b in zip(after, after[1:])), after)
        self.assertEqual(after[-1], 20)                 # back to the standing schedule
        self.assertLessEqual(max(after), 100)
        supply.assert_no_duplicates()

    def test_one_hundred_per_run_is_a_supply_number_not_a_finished_number(self):
        # The best simulated day: never gated, an allowance big enough to ask for, and a
        # backlog limit wide enough to show the pure supply ceiling.
        rows, supply = self.simulate(["idle"] * len(CRON_HOURS), fixed_budget=self.RICH,
                                     settings=self.settings(queue_backlog_limit=5000))
        self.assertEqual(supply.offered_total, 40 + 60 + 80 + 100 * 12)
        self.assertEqual([row["batch"] for row in rows[3:]], [100] * 12)
        finished = sum(row["drained"] for row in rows)
        self.assertEqual(len(supply.done), finished)
        self.assertLess(finished, 1000)                 # only the dispatch hours are drained
        self.assertAlmostEqual(86_400 / self.PHASH_SECONDS_PER_FILM, 1288, delta=1)
        self.assertAlmostEqual(1000 * self.PHASH_SECONDS_PER_FILM / 3600.0, 18.62, delta=0.01)
        supply.assert_no_duplicates()

class ScheduleWiringTests(PaceTestCase):
    def test_the_standing_batch_is_still_the_environment_knob(self):
        from common import system_schedules
        self.assertEqual(system_schedules.standing_phash_batch(), 20)
        with patch.dict(os.environ, {"TELEGRAM_PHASH_BATCH_SIZE": "35"}):
            self.assertEqual(system_schedules.standing_phash_batch(), 35)
        for junk in ("", "many", None):
            with patch.dict(os.environ, {"TELEGRAM_PHASH_BATCH_SIZE": junk or "x"}):
                self.assertEqual(system_schedules.standing_phash_batch(), 20)

    def test_the_schedule_decides_the_batch_when_it_writes_the_job(self):
        from common import system_schedules
        entry = system_schedules._JOB_SYSTEM_SCHEDULES["phash-generation"]
        self.assertTrue(callable(entry[1]["limit"]))
        with patch("common.face_pace.batch_for", return_value=70):
            resolved = system_schedules._resolve_payload(None, entry[1])
        self.assertEqual(resolved, {"limit": 70})
        # a plain value is left alone, so no other schedule changed shape
        self.assertEqual(system_schedules._resolve_payload(None, {"automatic": True}),
                         {"automatic": True})

    def test_a_schedule_that_cannot_consult_the_profile_still_offers_the_standing_batch(self):
        from common import system_schedules
        with patch("common.face_pace.batch_for", side_effect=RuntimeError("no profile")):
            self.assertEqual(system_schedules._paced_phash_limit(FakeConn(fails=True)), 20)
        with patch.dict(os.environ, {"TELEGRAM_PHASH_BATCH_SIZE": "30"}), \
                patch("common.face_pace.batch_for", side_effect=RuntimeError("no profile")):
            self.assertEqual(system_schedules._paced_phash_limit(None), 30)

    def test_a_disabled_profile_hands_the_operator_number_back_untouched(self):
        # "Easy revert to 20" means the profile must not quietly re-interpret the
        # standing configuration while it is off: 5000 stays 5000, as it was before.
        # The one thing that can still refuse the pass is the disk floor, tested next.
        from common import system_schedules
        with patch.dict(os.environ, {"TELEGRAM_PHASH_BATCH_SIZE": "5000"}):
            self.assertEqual(system_schedules._paced_phash_limit(None), 5000)

    def test_the_phash_scan_stops_at_the_floor_with_the_profile_off(self):
        # rollguard 6.1, end to end: the scheduled pHash batch is written with a limit
        # resolved at dispatch time, so the floor has to reach it even though the profile
        # is off in the deployed stack. A zero leaves the slot owed instead of queueing a
        # job the worker would only refuse to claim.
        from common import system_schedules
        ambient = patch("common.face_pace._default_governor",
                        return_value=FakeGovernor(known_snapshot(), blocked=True))
        ambient.start()
        self.addCleanup(ambient.stop)
        self.assertFalse(pace.load_settings().enabled)   # the production shape
        self.assertEqual(system_schedules._paced_phash_limit(None), 0)
        entry = system_schedules._JOB_SYSTEM_SCHEDULES["phash-generation"]
        self.assertEqual(system_schedules._resolve_payload(None, entry[1]), {"limit": 0})

    def test_an_enabled_profile_cannot_be_asked_above_the_ceiling(self):
        from common import system_schedules
        with patch.dict(os.environ, {"TELEGRAM_PHASH_BATCH_SIZE": "5000",
                                     "FACE_PACE_ENABLED": "true",
                                     "FACE_PACE_STATE_PATH": self.state_path}), \
                patch("common.face_pace.governor_snapshot", return_value=None):
            self.assertEqual(system_schedules._paced_phash_limit(None), 100)


class ToolWiringTests(PaceTestCase):
    def test_the_tool_still_defaults_to_twenty_films(self):
        import tools.face_only_analysis as tool
        self.assertEqual(tool.STANDING_MAX_FILMS, 20)
        self.assertEqual(tool._paced_max_films(FakeConn(pending=100, avg_bytes=float(AVG_BYTES))),
                         20)

    def test_the_nightly_face_batch_stops_at_the_floor_with_the_profile_off(self):
        # The tool asks for its batch the same way the schedule does, so the same floor
        # reaches it; max_films=0 is an immediate stop, and the report still prints the
        # number it was allowed, so a refused pass is never mistaken for an empty one.
        import tools.face_only_analysis as tool
        ambient = patch("common.face_pace._default_governor",
                        return_value=FakeGovernor(known_snapshot(), blocked=True))
        ambient.start()
        self.addCleanup(ambient.stop)
        self.assertEqual(tool._paced_max_films(FakeConn(pending=100,
                                                        avg_bytes=float(AVG_BYTES))), 0)

    def test_the_tool_follows_the_profile_only_when_it_is_switched_on(self):
        import tools.face_only_analysis as tool
        conn = FakeConn(pending=100, avg_bytes=float(AVG_BYTES), avg_seconds=67.0)
        with patch.dict(os.environ, {"FACE_PACE_ENABLED": "true",
                                     "FACE_PACE_STATE_PATH": self.state_path}), \
                patch("common.face_pace.governor_snapshot", return_value=known_snapshot()), \
                patch("common.face_pace.remaining_daily_bytes", return_value=DAILY_BUDGET):
            self.assertEqual(tool._paced_max_films(conn), 40)

    def test_a_broken_profile_is_the_standing_batch_and_never_a_failed_run(self):
        import tools.face_only_analysis as tool
        with patch("common.face_pace.batch_for", side_effect=RuntimeError("boom")):
            self.assertEqual(tool._paced_max_films(None), 20)

    def test_the_parsed_default_defers_to_the_profile(self):
        import tools.face_only_analysis as tool
        captured = {}
        with patch.object(tool, "report",
                          lambda db_url, args: captured.update(vars(args))
                          or {"ok": True, "mode": "dry-run"}), \
                patch.object(tool.signal, "signal", lambda *_a: None):
            tool.main(["--db-url", "postgresql://synthetic.invalid/db"])
        self.assertIsNone(captured["max_films"])   # absent -> resolved against the profile
        self.assertEqual(captured["limit"], 300)

    def test_a_run_without_the_flag_asks_the_profile_and_files_that_batch(self):
        import tools.face_only_analysis as tool
        filed = {}

        def fake_run(conn, **kwargs):
            filed.update(kwargs)
            return {"queued": 0, "by_reason": {}}

        with patch.object(tool.db, "connect", return_value=FakeConn(pending=0)), \
                patch.object(tool, "_clamped_settings", return_value={}), \
                patch.object(tool, "extractor", lambda settings: lambda **kw: {}), \
                patch.object(tool.face_only, "cohort", return_value=[]), \
                patch.object(tool.face_only, "confirmed_duplicate_losers",
                             return_value=["synthetic:film:gone"]), \
                patch.object(tool.face_only, "confirmed_duplicate_films_in_scope",
                             return_value=0), \
                patch.object(tool, "_gate", return_value=(None, {"eligible": 0, "cost": {}})), \
                patch.object(tool, "_paced_max_films", return_value=55) as paced, \
                patch.object(tool.face_only, "run", fake_run):
            result = tool.report("postgresql://synthetic.invalid/db", SimpleNamespace(
                execute=True, video_id=[], limit=10, include_cast=False, retry_terminal=False,
                include_duplicate_losers=False, max_films=None, via_worker=False,
                worker_passes=0, run_id="synthetic"))
        self.assertTrue(result["ok"])
        paced.assert_called_once()
        self.assertEqual(filed["max_films"], 55)
        self.assertEqual(result["max_films"], 55)

    def test_an_explicit_max_films_always_wins(self):
        import tools.face_only_analysis as tool
        captured = {}

        def fake_report(db_url, args):
            captured.update(vars(args))
            return {"ok": True, "mode": "dry-run"}

        paced = patch.object(tool, "_paced_max_films", side_effect=AssertionError("called"))
        with paced, patch.object(tool, "report", fake_report), \
                patch.object(tool.signal, "signal", lambda *_a: None):
            self.assertEqual(tool.main(["--max-films", "7", "--db-url",
                                       "postgresql://synthetic.invalid/db"]), 0)
        self.assertEqual(captured["max_films"], 7)
        self.assertEqual(captured["limit"], 300)



class DatabasePaceTests(PaceTestCase, PgTestCase):
    """The queue's own rules at a batch of 100, on synthetic films only."""

    def _films(self, count: int) -> list[str]:
        ids = []
        with self.conn:
            for index in range(count):
                video_id = f"synthetic:pace:{index}"
                self.conn.execute(
                    "INSERT INTO videos (id, provider, title, duration, playable,"
                    " file_size_bytes) VALUES (%s,'telegram',%s,1200,1,75590000)",
                    (video_id, f"synthetic film {index}"))
                ids.append(video_id)
        return ids

    def _measured_history(self) -> None:
        """Give the profile a cost it can measure: finished jobs the history query can see."""
        from common import phash_backfill
        phash_backfill.enqueue(self.db_url, phash_backfill.candidates(self.conn, limit=40))
        self.conn.commit()
        with self.conn:
            self.conn.execute(
                "UPDATE video_phash_jobs SET state='done', finished_at=now(),"
                " bytes_read=%s, processing_duration_ms=67040 WHERE job_kind='phash'",
                (float(AVG_BYTES),))

    def test_pending_depth_counts_the_real_queues(self):
        self.assertEqual(pace.pending_jobs(self.conn), 0)
        ids = self._films(3)
        from common import phash_backfill
        chosen = phash_backfill.candidates(self.conn, limit=100)
        self.assertEqual(len(chosen), 3)
        phash_backfill.enqueue(self.db_url, chosen)
        self.conn.commit()
        self.assertEqual(pace.pending_jobs(self.conn), 3)
        with self.conn:
            self.conn.execute("UPDATE video_phash_jobs SET state='done'")
        self.assertEqual(pace.pending_jobs(self.conn), 0)
        self.assertEqual(pace.pending_jobs(None), None)
        self.assertTrue(ids)

    def test_a_batch_of_a_hundred_offers_no_film_twice(self):
        from common import phash_backfill
        self._films(120)
        first = phash_backfill.candidates(self.conn, limit=100)
        self.assertEqual(len(first), 100)
        self.assertEqual(len({film["video_id"] for film in first}), 100)
        queued = phash_backfill.enqueue(self.db_url, first)
        self.conn.commit()
        self.assertEqual(queued["queued"], 100)
        # the same batch again: the queue already holds every one of them
        again = phash_backfill.enqueue(self.db_url, first)
        self.conn.commit()
        self.assertEqual(again["queued"], 0)
        self.assertEqual(len(again["existing"]), 100)
        # A film occupies two job rows (fingerprint + thumbnail), so the row count is not the
        # film count; what must hold is that no film was placed twice for the same kind.
        rows = self.conn.execute(
            "SELECT count(*), count(DISTINCT video_id), count(DISTINCT video_id || job_kind)"
            " FROM video_phash_jobs WHERE state IN ('queued','processing')").fetchone()
        self.assertEqual(rows, (200, 100, 200))
        self.assertEqual(len(phash_backfill.candidates(self.conn, limit=100)), 20)
        self.assertEqual(pace.pending_jobs(self.conn), 100)

    def test_the_pace_profile_reads_the_real_depth_and_still_keeps_its_own_limits(self):
        from common import phash_backfill
        self._films(400)
        phash_backfill.enqueue(self.db_url, phash_backfill.candidates(self.conn, limit=400))
        self.conn.commit()
        self.assertEqual(pace.pending_jobs(self.conn), 400)
        governor = FakeGovernor(known_snapshot())
        with patch("common.face_pace.remaining_daily_bytes", return_value=DAILY_BUDGET):
            decision = pace.decide_batch(self.conn, settings=self.settings(), governor=governor,
                                        clock=Clock(), state=None, persist=False)
        self.assertEqual(decision.reasons, ("queue_backlog",))
        self.assertEqual((decision.batch, decision.ramp_index), (20, 0))

    def test_the_per_film_cost_of_a_day_with_no_finished_jobs_is_unknown(self):
        self._films(5)
        self.assertIsNone(pace.average_bytes_per_film(self.conn))
        self.assertIsNone(pace.average_bytes_per_film(None))
        with patch("common.face_pace.governor_snapshot", return_value=known_snapshot()), \
                patch("common.face_pace.remaining_daily_bytes", return_value=DAILY_BUDGET):
            decision = pace.decide_batch(self.conn, settings=self.settings(),
                                         governor=FakeGovernor(known_snapshot()),
                                         clock=Clock(), state=None, persist=False)
        self.assertIn("cost_unknown", decision.reasons)
        self.assertEqual((decision.batch, decision.ramp_index), (20, 0))

    def test_a_replayed_ramp_survives_a_restart_of_the_process(self):
        # The ramp lives in a file, not in this process, so a cron run after a restart
        # continues where the day stopped instead of starting over from the base batch.
        self._films(40)
        self._measured_history()
        self.assertAlmostEqual(pace.average_bytes_per_film(self.conn), float(AVG_BYTES))
        with patch("common.face_pace.remaining_daily_bytes", return_value=DAILY_BUDGET), \
                patch("common.face_pace.governor_snapshot", return_value=known_snapshot()):
            settings = self.settings()
            first = pace.decide_batch(self.conn, settings=settings,
                                      governor=FakeGovernor(known_snapshot()),
                                      clock=Clock(now=1000.0), state=None, persist=True)
            second = pace.decide_batch(self.conn, settings=settings,
                                       governor=FakeGovernor(known_snapshot()),
                                       clock=Clock(now=5000.0), state=None, persist=True)
        self.assertEqual((first.batch, second.batch), (40, 60))
        self.assertEqual(json.loads(Path(self.state_path).read_text())["ramp_index"], 2)
