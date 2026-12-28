"""BUFFER825: the evidence an operator needs before switching the committed reserve on.

Nothing here activates anything.  Every case either pins the shipped default (off) or drives the
planner and the real stream path against fakes: no network, no media, no database, no provider,
no wall-clock timers.  Seven questions from ROADMAP etapa 4 / "Następnie 1":

1. flag         -- what the shipped image does, and which values count as operator consent;
2. hysteresis   -- the advice-churn ceiling the roadmap asks for (<= 4 changes per hour);
3. small memory -- pressure and the RAM ceiling override the dwell in both directions;
4. fast link    -- an oscillating link ratchets the reserve up and never retreats on one sample;
5. seeks        -- window retirement still holds while the reserve is committed;
6. withdrawal   -- what a rollback costs, and whether any committed state survives it;
7. old clients  -- the advice payload a released client reads stays additive and acceptable.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from resolver.buffer_hysteresis import ReserveHysteresis
from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.transfer_metrics import get_transfer_metrics

from tests.test_buffer_plan15_reserve_hysteresis import (
    ENV_FLAG,
    FLAPPING_LINK,
    REAL_MEDIAN_BITRATE,
    SAMPLE_INTERVAL_S,
    _flips,
    _MockGovernor,
)
from tests.test_seek824_superseded_transfer import (
    BLOCK,
    KEY,
    TOTAL,
    data,
    manager,
    pull,
    settle,
)

#: One hour of plan refreshes at the cadence the resolver samples at (every 4th block).
ONE_HOUR_SAMPLES = int(3600 // SAMPLE_INTERVAL_S)
OTHER = "tg:chan:2:doc:245760"

#: ``get_adaptive_advice()`` as released in 0.8.24.  A pilot may only add keys: a released client
#: (Android TV 0.1.126, web 0.2.10, desktop 0.2.103) must never see one vanish or change type.
V824_ADVICE_KEYS = frozenset({
    "abandoned_cancel_bytes", "cancelled_post_seek_bytes", "cancelled_post_seek_jobs",
    "desired_buffer_seconds", "ewma_throughput_mbps", "max_buffer_ms", "memory_pressure",
    "min_buffer_ms", "parallel_downloads", "reason", "rebuffer_ms", "recommended_profile",
    "reserve_for_active_item", "reserve_held", "reserve_transitions", "target_buffer_seconds",
})
V824_PROFILES = frozenset({"low_memory", "large", "standard", "fast_start"})

##: Everything the 0.8.25 pilot adds on top of the released 16 keys: three keys binding the
##: answer to the asking session, four describing the process-wide reserve.
PILOT_ADVICE_KEYS = frozenset({
    "advice_bound", "advice_item_id", "advice_scope",
    "reserve_budget", "reserve_item_diagnostics", "reserve_live_items", "reserve_scope",
})


class _Harness(unittest.TestCase):
    """Manager built the way production builds it, with a fake governor snapshot."""

    def setUp(self) -> None:
        self.governor = _MockGovernor(mem_util=0.25, level=0)

    def _mgr(self, **overrides) -> ParallelTelegramStreamManager:
        cfg = {
            "workers": 4, "global_workers": 6, "block_size": 524288,
            "read_ahead_bytes": 32 * 1024 * 1024, "max_cache_bytes": 64 * 1024 * 1024,
            "resource_governor": self.governor,
        }
        cfg.update(overrides)
        return ParallelTelegramStreamManager(**cfg)

    def _drive(self, mgr, key, steps, *, bitrate=REAL_MEDIAN_BITRATE, start=1000.0):
        """Feed the real planner one committed sample every ``SAMPLE_INTERVAL_S``."""
        now = [start]
        mgr._reserve._clock = lambda: now[0]
        desired, committed = [], []
        for tp, inst in steps:
            mgr._key_throughput_bps[key] = tp
            mgr._key_instability[key] = inst
            desired.append(mgr.compute_stream_buffer_plan(key=key, bitrate_bps=bitrate))
            committed.append(mgr.committed_stream_buffer_plan(key=key, bitrate_bps=bitrate))
            now[0] += SAMPLE_INTERVAL_S
        return desired, committed

    def _hourly_flapping(self):
        """The real 15-sample flapping pattern, replayed for an hour of watching."""
        from itertools import cycle, islice

        return list(islice(cycle(FLAPPING_LINK), ONE_HOUR_SAMPLES))


class FlagConsentTest(_Harness):
    """1. The shipped default is off; consent is an explicit truthy value and nothing else."""

    def test_the_shipped_image_leaves_the_reserve_uncommitted(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            mgr = self._mgr()
            raw, committed = self._drive(mgr, KEY, self._hourly_flapping())
            self.assertFalse(mgr._reserve.enabled)
            self.assertEqual(
                [p.read_ahead_blocks for p in committed],
                [p.read_ahead_blocks for p in raw],
                "without operator consent the plan must replay the instantaneous window",
            )
            self.assertEqual(mgr._reserve.transitions, 0)
            self.assertFalse([p for p in committed if p.reason.endswith("+held")])
            self.assertFalse(mgr.get_adaptive_advice()["reserve_held"])

    def test_every_documented_off_value_withdraws_consent(self) -> None:
        for raw in ("0", "false", "no", "off", "OFF", "False", " 0 ", "", "0x1"):
            with patch.dict(os.environ, {ENV_FLAG: raw}):
                self.assertFalse(self._mgr()._reserve.enabled, raw)

    def test_only_explicit_truthy_values_grant_consent(self) -> None:
        for raw in ("1", "true", "yes", "on", "TRUE", "On", " YES "):
            with patch.dict(os.environ, {ENV_FLAG: raw}):
                self.assertTrue(self._mgr()._reserve.enabled, raw)
        for raw in ("2", "-1", "tru", "true1", "one", "1e0", "none", "\\", "  "):
            with patch.dict(os.environ, {ENV_FLAG: raw}):
                self.assertFalse(self._mgr()._reserve.enabled, raw)

    def test_no_compose_file_or_env_example_pre_enables_the_pilot(self) -> None:
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in ("docker-compose.yml", "compose.standalone.yml",
                    "release/standalone/docker-compose.yml"):
            with open(os.path.join(here, rel), encoding="utf-8") as fh:
                lines = [ln for ln in fh.read().splitlines() if ENV_FLAG in ln]
            self.assertEqual(len(lines), 1, rel)
            self.assertRegex(lines[0], r":-?\s*false\}", rel)
        with open(os.path.join(here, ".env.example"), encoding="utf-8") as fh:
            self.assertRegex(fh.read(), rf"(?m)^{ENV_FLAG}=false$")


class WithdrawalTest(_Harness):
    """6. Rollback: what it costs, and whether committed state survives it."""

    def test_the_flag_is_captured_when_the_manager_is_built(self) -> None:
        """A running resolver keeps its decision, so withdrawal means restarting the process."""
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
        with patch.dict(os.environ, {ENV_FLAG: "0"}):
            self.assertTrue(mgr._reserve.enabled, "the live manager was built with consent")
            self.assertFalse(self._mgr()._reserve.enabled, "the restarted process is the kill switch")
        mgr._reserve.commit(KEY, buffer_seconds=40.0, read_ahead_blocks=24, reason="unstable_link")
        self.assertEqual(mgr._reserve.peek(KEY).read_ahead_blocks, 24)

    def test_a_restarted_manager_reproduces_the_pre_activation_numbers_exactly(self) -> None:
        steps = self._hourly_flapping()
        with patch.dict(os.environ, {ENV_FLAG: "0"}):
            never = [p.read_ahead_blocks for p in self._drive(self._mgr(), KEY, steps)[1]]
            never_reasons = [p.reason for p in self._drive(self._mgr(), KEY, steps)[1]]
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            activated = [p.read_ahead_blocks for p in self._drive(self._mgr(), KEY, steps)[1]]
            self.assertNotEqual(activated, never, "the pilot must actually change something")
        with patch.dict(os.environ, {ENV_FLAG: "0"}):
            after = self._drive(self._mgr(), KEY, steps)
        self.assertEqual([p.read_ahead_blocks for p in after[1]], never)
        self.assertEqual([p.reason for p in after[1]], never_reasons)
        self.assertEqual([p.buffer_seconds for p in after[1]],
                         [p.buffer_seconds for p in after[0]])

    def test_the_kill_switch_leaves_no_committed_window_behind(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            warm = self._mgr()
            self._drive(warm, KEY, [(6_000_000.0, 1.0)] * 4)
            self.assertGreater(warm._reserve.peek(KEY).read_ahead_blocks, 0)
        with patch.dict(os.environ, {ENV_FLAG: "0"}):
            cold = self._mgr()
            self.assertIsNone(cold._reserve.peek(KEY))
            shallow = cold.committed_stream_buffer_plan(key=KEY, bitrate_bps=8_000_000)
            self.assertEqual(
                (shallow.read_ahead_blocks, shallow.reason),
                (cold.compute_stream_buffer_plan(key=KEY, bitrate_bps=8_000_000).read_ahead_blocks,
                 cold.compute_stream_buffer_plan(key=KEY, bitrate_bps=8_000_000).reason),
                "off must mean the instantaneous plan, byte for byte",
            )


class ChurnCeilingTest(_Harness):
    """2. The roadmap's own criterion: advice churn <= 4 changes/hour on one session."""

    def test_one_hour_of_the_flapping_real_population_stays_under_four_moves(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            raw, committed = self._drive(mgr, KEY, self._hourly_flapping())
        raw_blocks = [p.read_ahead_blocks for p in raw]
        held_blocks = [p.read_ahead_blocks for p in committed]
        self.assertGreater(_flips(raw_blocks), 4, "unmitigated, the same link churns every hour")
        self.assertLessEqual(_flips(held_blocks), 4, "ROADMAP Następnie 1 churn ceiling")
        self.assertEqual(mgr._reserve.transitions, _flips(held_blocks))
        self.assertGreater(max(held_blocks), min(held_blocks), "the reserve still adapts")

    def test_a_sustained_recovery_releases_the_depth_instead_of_ratcheting(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            _, committed = self._drive(
                mgr, KEY, [(6_000_000.0, 1.0)] * 4 + [(10_000_000.0, 0.0)] * 12)
        held = [p.read_ahead_blocks for p in committed]
        self.assertEqual(held[:4], [held[0]] * 4)
        self.assertLess(held[-1], held[4], "the depth must not be permanent")
        self.assertEqual(_flips(held), 1)

    def test_a_reserve_that_sticks_at_max_is_visible_in_the_diagnostics(self) -> None:
        """The stickiness that meets the churn ceiling is the pilot's own stop signal."""
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            raw, committed = self._drive(mgr, KEY, self._hourly_flapping())
            diag = mgr._reserve.diagnostics(KEY)
        held_blocks = [p.read_ahead_blocks for p in committed]
        self.assertEqual(diag["transitions"], _flips(held_blocks))
        self.assertGreater(diag["holds"], 100, "the flapping samples were held, not obeyed")
        self.assertEqual(diag["committed_blocks"], held_blocks[-1])
        self.assertTrue(diag["pending_blocks"] is None
                        or diag["pending_blocks"] < diag["committed_blocks"], diag)
        self.assertGreater(diag["committed_blocks"], min(p.read_ahead_blocks for p in raw),
                           "so the committed reserve ends the hour deeper than the link asks for")
        self.assertGreater(diag["seconds_since_change"], 3000.0,
                           "and the operator can see how long it has been held")


class VariableLinkTest(_Harness):
    """4. A link that changes its mind every sample must not shrink the viewer's reserve."""

    def test_the_committed_window_only_ever_moves_to_a_level_the_planner_asked_for(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            raw, committed = self._drive(mgr, KEY, self._hourly_flapping())
        asked: set[int] = set()
        for want, got in zip(raw, committed):
            asked.add(want.read_ahead_blocks)
            self.assertIn(got.read_ahead_blocks, asked)
            self.assertGreaterEqual(got.read_ahead_blocks, 1)

    def test_a_link_that_oscillates_never_gives_up_the_deeper_reserve(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            raw, committed = self._drive(mgr, KEY, self._hourly_flapping())
        held = [p.read_ahead_blocks for p in committed]
        retreats = [i for i in range(1, len(held)) if held[i] < held[i - 1]]
        self.assertEqual(retreats, [], "an alternating link must not walk the reserve back")
        self.assertLess(_flips(held), _flips([p.read_ahead_blocks for p in raw]),
                        "the committed window moves far less than the sampled one")

    def test_the_deep_direction_is_immediate_and_the_shallow_one_is_not(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            now = [1000.0]
            mgr._reserve._clock = lambda: now[0]
            mgr._key_throughput_bps[KEY] = 10_000_000.0
            mgr._key_instability[KEY] = 0.0
            shallow = mgr.committed_stream_buffer_plan(key=KEY, bitrate_bps=REAL_MEDIAN_BITRATE)
            now[0] += 1.0
            mgr._key_instability[KEY] = 1.0
            deep = mgr.committed_stream_buffer_plan(key=KEY, bitrate_bps=REAL_MEDIAN_BITRATE)
            self.assertGreater(deep.read_ahead_blocks, shallow.read_ahead_blocks,
                               "an unstable link deepens the reserve on the very next sample")
            now[0] += 1.0
            mgr._key_instability[KEY] = 0.0
            retreat = mgr.committed_stream_buffer_plan(key=KEY, bitrate_bps=REAL_MEDIAN_BITRATE)
        self.assertEqual(retreat.read_ahead_blocks, deep.read_ahead_blocks,
                         "one recovered sample must not starve the viewer")
        self.assertTrue(retreat.reason.endswith("+held"))


class SmallMemoryTest(_Harness):
    """3. Memory pressure and the RAM ceiling override the dwell in both directions."""

    def test_pressure_shrinks_the_committed_reserve_at_once(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            self._drive(mgr, KEY, [(6_000_000.0, 1.0)] * 3)
            deep = mgr._reserve.peek(KEY).read_ahead_blocks
            self.governor.mem_util = 0.95
            pressed = mgr.committed_stream_buffer_plan(
                key=KEY, bitrate_bps=REAL_MEDIAN_BITRATE, gov_snapshot=self.governor.snapshot())
        self.assertGreater(deep, 4)
        self.assertLessEqual(pressed.read_ahead_blocks, 4)
        self.assertLessEqual(pressed.buffer_seconds, 8.0)
        self.assertEqual(pressed.reason, "memory_pressure")
        self.assertGreaterEqual(pressed.read_ahead_blocks, 1)

    def test_the_budget_never_starves_the_position_being_watched(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            self._drive(mgr, KEY, [(6_000_000.0, 1.0)] * 3)
            for reserved_mib in (32, 63, 64, 70):
                mgr._reserved_inflight_bytes = reserved_mib * 1024 * 1024
                squeezed = mgr.committed_stream_buffer_plan(key=KEY, bitrate_bps=REAL_MEDIAN_BITRATE)
                self.assertGreaterEqual(mgr._reserve_ceiling_blocks(), 1, reserved_mib)
                self.assertGreaterEqual(squeezed.read_ahead_blocks, 1, reserved_mib)
                self.assertLessEqual(squeezed.read_ahead_blocks, mgr._reserve_ceiling_blocks(),
                                     reserved_mib)

    def test_the_state_stays_bounded_across_many_files(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            for i in range(400):
                mgr.committed_stream_buffer_plan(key=f"tg:-1001:{i}:doc",
                                                 bitrate_bps=REAL_MEDIAN_BITRATE)
        self.assertLessEqual(len(mgr._reserve._by_key), 128)
        self.assertLessEqual(len(mgr._key_bitrate_bps), 128)
        self.assertLessEqual(len(mgr._viewing_streams), 128)


class _StreamHarness(unittest.IsolatedAsyncioTestCase):
    """Real stream path against a fake provider that only answers from memory."""

    async def asyncSetUp(self) -> None:
        get_transfer_metrics().reset()
        self._env = patch.dict(os.environ, {ENV_FLAG: "1"})
        self._env.start()
        self.calls: list[tuple[str, int]] = []
        self.mgr = manager(read_ahead_bytes=BLOCK * 16, max_cache_bytes=BLOCK * 400)
        self.gens: list = []

    async def asyncTearDown(self) -> None:
        for gen in self.gens:
            await gen.aclose()
        await settle(40)
        await self.mgr.close()
        get_transfer_metrics().reset()
        self._env.stop()

    def _fetch(self, key: str):
        calls = self.calls

        async def _fetch(offset: int, length: int) -> bytes:
            calls.append((key, offset // BLOCK))
            await settle(3)
            return data(offset, length)

        return _fetch

    def _window(self, key: str, start_blk: int, blocks: int, session: str):
        gen = self.mgr.stream(
            key=key, offset=start_blk * BLOCK, length=blocks * BLOCK, total=TOTAL,
            fetch=self._fetch(key), bitrate_bps=REAL_MEDIAN_BITRATE, playback_session_id=session,
        )
        self.gens.append(gen)
        return gen


class FrequentSeekWhileCommittedTest(_StreamHarness):
    """5. Seeks: the B1/B2 retirement contract has to hold with the reserve committed."""

    async def test_a_seek_leaves_no_request_behind_in_the_abandoned_window(self) -> None:
        windows = [(0, 40), (60, 30), (20, 25), (95, 20)]
        for start_blk, count in windows:
            marker = len(self.calls)
            gen = self._window(KEY, start_blk, count, "sess825")
            chunks: list[bytes] = []
            await pull(gen, chunks, 4)
            await settle(60)
            outside = [blk for key, blk in self.calls[marker:]
                       if key == KEY and not start_blk <= blk < start_blk + count]
            self.assertEqual(
                outside, [],
                f"requests outside the new window {start_blk}..{start_blk + count}: "
                f"{sorted(set(outside))}",
            )
            self.assertTrue(chunks)

        self.assertGreaterEqual(self.mgr._cancelled_post_seek_jobs, 1)
        self.assertEqual(self.mgr._cancelled_post_seek_bytes % BLOCK, 0)
        registered = self.mgr._session_streams.get((KEY, "sess825"), {})
        superseded = [c for c in registered if getattr(c, "superseded", False)]
        self.assertGreaterEqual(len(superseded), len(windows) - 1,
                                "every window the session left behind is marked retired")
        for consumer in superseded:
            self.assertFalse(registered[consumer][0],
                             "a superseded reader may be parked, but must hold no live job")
        self.assertLessEqual(
            self.mgr._current_cache_bytes + self.mgr._reserved_inflight_bytes, 400 * BLOCK)
        state = self.mgr._reserve.peek(KEY)
        self.assertIsNotNone(state, "the reserve belongs to the file, not to one window")
        self.assertLessEqual(state.read_ahead_blocks, self.mgr._reserve_ceiling_blocks())

    async def test_the_committed_reserve_does_not_reach_into_another_film(self) -> None:
        first = self._window(KEY, 0, 40, "sessA")
        await pull(first, [], 4)
        await settle(60)
        before = len(self.calls)
        second = self._window(OTHER, 5, 12, "sessB")
        await pull(second, [], 4)
        await settle(60)

        ranges = {KEY: (0, 39), OTHER: (5, 16)}
        for key, blk in self.calls[before:]:
            lo, hi = ranges[key]
            self.assertTrue(lo <= blk <= hi,
                            f"{key} block {blk} outside its own watched window {lo}..{hi}")
        blocks_after = [blk for key, blk in self.calls[before:] if key == OTHER]
        self.assertTrue(blocks_after, "the second film does fetch for itself")
        self.assertIsNotNone(self.mgr._reserve.peek(OTHER))
        self.assertGreater(self.mgr._reserve.peek(KEY).read_ahead_blocks, 0)

    async def test_rapid_seeks_leave_no_registrations_or_pins(self) -> None:
        for start_blk in (0, 30, 55, 70, 85, 100):
            gen = self._window(KEY, start_blk, 15, "sessBurst")
            await pull(gen, [], 3)
            await settle(40)
        for gen in self.gens:
            await gen.aclose()
        await settle(60)

        self.assertIsNone(self.mgr._session_streams.get((KEY, "sessBurst")))
        self.assertEqual(self.mgr._running_jobs_by_key.get(KEY, 0), 0)
        for (key, block), entry in self.mgr._cache.items():
            self.assertEqual(entry.pinned_count, 0, (key, block))
        self.assertLessEqual(self.mgr._current_cache_bytes, 400 * BLOCK)

    async def test_another_viewers_seek_does_not_cut_this_viewers_stream(self) -> None:
        mine = self._window(KEY, 40, 30, "mine")
        chunks: list[bytes] = []
        await pull(mine, chunks, 3)
        jumper = self._window(KEY, 0, 10, "jumper")
        await pull(jumper, [], 2)
        await settle(60)

        self.assertTrue(await pull(mine, chunks, 4), "a live window must keep delivering")
        self.assertEqual(len(chunks), 7)


class LegacyClientAdviceTest(_Harness):
    """7. Released clients must see the same contract, only more keys."""

    def _advice(self, enabled: bool, *, mem_util: float = 0.25):
        with patch.dict(os.environ, {ENV_FLAG: "1" if enabled else "0"}):
            mgr = self._mgr(resource_governor=_MockGovernor(mem_util=mem_util, level=0))
            mgr.note_playback_item(KEY, REAL_MEDIAN_BITRATE)
            mgr._viewing_streams[KEY] = 1
            mgr._key_throughput_bps[KEY] = 6_000_000.0
            mgr._key_instability[KEY] = 0.9
            return mgr, mgr.get_adaptive_advice()

    def test_the_payload_only_gains_keys_and_keeps_their_types(self) -> None:
        reference = self._advice(False)[1]
        for enabled in (False, True):
            _, advice = self._advice(enabled)
            self.assertTrue(V824_ADVICE_KEYS <= set(advice),
                            sorted(V824_ADVICE_KEYS - set(advice)))
            for key in V824_ADVICE_KEYS:
                self.assertIsInstance(advice[key], type(reference[key]), key)
            # The merged pilot surface, named rather than counted: a count would still pass
            # if one of these vanished, and the session binding and the reserve scope are two
            # different questions, so both must be answerable at once.
            self.assertEqual(set(advice) - V824_ADVICE_KEYS, PILOT_ADVICE_KEYS,
                             "a pilot may not invent a large new surface")

    def test_no_released_player_can_reject_the_advised_window(self) -> None:
        """The Android TV reader rejects a non-positive target or an inverted range; neither may
        the committed reserve produce one, in either switch position or under memory pressure."""
        for enabled in (False, True):
            for mem_util in (0.25, 0.7, 0.95):
                advice = self._advice(enabled, mem_util=mem_util)[1]
                self.assertGreater(advice["target_buffer_seconds"], 0)
                self.assertLessEqual(advice["target_buffer_seconds"], 60.0)
                self.assertLessEqual(advice["min_buffer_ms"], advice["max_buffer_ms"])
                self.assertGreater(advice["rebuffer_ms"], 0)
                self.assertLessEqual(advice["rebuffer_ms"], advice["max_buffer_ms"])
                self.assertIn(advice["recommended_profile"], V824_PROFILES)
                self.assertGreaterEqual(advice["parallel_downloads"], 1)
                self.assertLessEqual(advice["parallel_downloads"], 4)

    def test_the_held_advice_window_follows_the_commit_not_the_last_sample(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            now = [500.0]
            mgr._reserve._clock = lambda: now[0]
            mgr.note_playback_item(KEY, REAL_MEDIAN_BITRATE)
            mgr._viewing_streams[KEY] = 1
            mgr._key_throughput_bps[KEY] = 3_500_000.0
            mgr._key_instability[KEY] = 1.0
            deep = mgr.get_adaptive_advice()
            now[0] += 1.0
            mgr._key_throughput_bps[KEY] = 10_000_000.0
            mgr._key_instability[KEY] = 0.0
            held = mgr.get_adaptive_advice()
        self.assertEqual(deep["target_buffer_seconds"], 40.0)
        self.assertTrue(held["reserve_held"])
        self.assertEqual(held["target_buffer_seconds"], 40.0)
        self.assertEqual(held["desired_buffer_seconds"], 12.0)

    def test_the_reserve_reports_churn_the_operator_can_stop_on(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            _, committed = self._drive(mgr, KEY, self._hourly_flapping())
            advice = mgr.get_adaptive_advice()
        self.assertEqual(advice["reserve_transitions"],
                         _flips([p.read_ahead_blocks for p in committed]))
        self.assertLessEqual(advice["reserve_transitions"], 4)


class ObservationPerturbationTest(_Harness):
    """The pilot's own observation must not be what moves the reserve.

    ``get_adaptive_advice()`` commits a sample on top of the stream's own refresh, so a client
    polling ``/api/v1/playback/capabilities`` feeds the hysteresis twice per cadence.  On RC824
    that alone turned 2 committed moves an hour into 240, i.e. the churn ceiling was broken by
    measuring it.
    """

    def test_a_second_shallow_sighting_in_the_same_instant_is_not_confirmation(self) -> None:
        now = [1000.0]
        rs = ReserveHysteresis(clock=lambda: now[0], enabled=True, retire_dwell_seconds=15.0)
        rs.commit(KEY, buffer_seconds=40.0, read_ahead_blocks=24, reason="unstable_link")
        held = [rs.commit(KEY, buffer_seconds=12.0, read_ahead_blocks=7, reason="fast_stable_link")
                for _ in range(2)]  # the same instant, twice: one poll landing on one refresh
        self.assertEqual([h.read_ahead_blocks for h in held], [24, 24])
        now[0] += 14.0
        self.assertEqual(
            rs.commit(KEY, buffer_seconds=12.0, read_ahead_blocks=7, reason="fast_stable_link")
            .read_ahead_blocks, 24, "the shallower target must be held for the dwell, not merely seen")
        now[0] += 1.0
        self.assertEqual(
            rs.commit(KEY, buffer_seconds=12.0, read_ahead_blocks=7, reason="fast_stable_link")
            .read_ahead_blocks, 7, "and it does release once it has been held")

    def test_hourly_polling_of_the_advice_endpoint_stays_under_the_churn_ceiling(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            now = [1000.0]
            mgr._reserve._clock = lambda: now[0]
            mgr.note_playback_item(KEY, REAL_MEDIAN_BITRATE)
            mgr._viewing_streams[KEY] = 1
            levels = []
            for tp, inst in self._hourly_flapping():
                mgr._key_throughput_bps[KEY] = tp
                mgr._key_instability[KEY] = inst
                mgr.committed_stream_buffer_plan(key=KEY, bitrate_bps=REAL_MEDIAN_BITRATE)
                now[0] += 0.005  # a poll a few milliseconds after the stream's own refresh
                mgr.get_adaptive_advice()
                now[0] += SAMPLE_INTERVAL_S
                levels.append(mgr._reserve.peek(KEY).read_ahead_blocks)
        self.assertLessEqual(mgr._reserve.transitions, 4,
                            "observation must not cost the pilot its churn ceiling")
        self.assertEqual(_flips(levels), mgr._reserve.transitions)
        self.assertEqual(levels[-1], max(levels), "the flapping link keeps the depth it earned")


class AdviceScopeTest(_Harness):
    """The claim the pilot may not make without proof: this advice is about the current film.

    rev824 §"Advice globalny" and verify-result §Brakujące poprawki 1: the capabilities endpoint
    takes no parameters, so ``get_adaptive_advice()`` answers for whichever file was watched last.
    With one viewer that is the current film; with two it is an arbitrary one.
    """

    def test_a_single_viewer_makes_the_advice_the_current_film(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            mgr.note_playback_item(KEY, REAL_MEDIAN_BITRATE)
            mgr._viewing_streams[KEY] = 2
            advice = mgr.get_adaptive_advice()
        self.assertEqual(advice["reserve_scope"], "item")
        self.assertEqual(advice["reserve_live_items"], 1)

    def test_two_concurrent_films_make_the_advice_a_global_hint(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            mgr.note_playback_item(KEY, 8_000_000)
            mgr.note_playback_item(OTHER, 1_000_000)
            mgr._viewing_streams[KEY] = 1
            mgr._viewing_streams[OTHER] = 1
            advice = mgr.get_adaptive_advice()
        self.assertEqual(advice["reserve_live_items"], 2)
        self.assertEqual(advice["reserve_scope"], "global")
        self.assertTrue(advice["reserve_for_active_item"],
                        "the existing key keeps its old meaning: a viewer exists somewhere")

    def test_nobody_watching_is_reported_as_such(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            advice = mgr.get_adaptive_advice()
        self.assertEqual(advice["reserve_scope"], "idle")
        self.assertEqual(advice["reserve_live_items"], 0)
        self.assertFalse(advice["reserve_for_active_item"])

    def test_the_pilot_can_read_the_committed_state_of_the_advised_file(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr()
            self._drive(mgr, KEY, [(6_000_000.0, 1.0)] * 3)
            mgr.note_playback_item(KEY, REAL_MEDIAN_BITRATE)
            mgr._viewing_streams[KEY] = 1
            advice = mgr.get_adaptive_advice()
        diag = advice["reserve_item_diagnostics"]
        self.assertTrue(diag["enabled"])
        self.assertEqual(diag["committed_blocks"], mgr._reserve.peek(KEY).read_ahead_blocks)
        self.assertEqual(diag["retire_dwell_seconds"], 15.0)
        self.assertGreaterEqual(diag["holds"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
