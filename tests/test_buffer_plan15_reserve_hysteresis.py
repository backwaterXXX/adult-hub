"""Deterministic stub tests for the committed adaptive reserve (ROADMAP etapa 4).

Three things are pinned here, with an injected clock, a stub fetch, no network, no database,
no media and no wall-clock-dependent assertions:

* the hysteresis rules: deepening at once, retreat only on confirmed evidence past the dead band
  and the retire dwell, plus the resource ceiling and the kill switch;
* the manager wiring: the reserve is committed per file, follows the item under watch, and never
  resizes background work;
* the cancel bookkeeping: only a superseded window counts as post-seek transfer saved, a
  teardown leaves abandoned bytes, and a block another reader shares is never interrupted.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

from resolver.buffer_hysteresis import HeldReserve, ReserveHysteresis, hysteresis_enabled
from resolver.telegram_stream import ParallelTelegramStreamManager
from resolver.transfer_metrics import get_transfer_metrics

ENV_FLAG = "PLAYBACK_BUFFER_HYSTERESIS_ENABLED"
# p50 bitrate of the real 72 h playback population (raport-probe72-recovery-2712 §4).
REAL_MEDIAN_BITRATE = 2_420_000
# One plan refresh is ~4 blocks, i.e. ~7 s at the median bitrate; the drive below uses it.
SAMPLE_INTERVAL_S = 7.0
# The 15 instantaneous samples the unmodified code produced for that population, in order.
FLAPPING_LINK = [
    (10_000_000.0, 0.0), (3_500_000.0, 0.0), (10_000_000.0, 0.0),
    (6_000_000.0, 0.9), (10_000_000.0, 0.0), (3_500_000.0, 0.0),
    (6_000_000.0, 0.3), (10_000_000.0, 0.0), (3_500_000.0, 0.0),
    (6_000_000.0, 0.9), (10_000_000.0, 0.0), (3_500_000.0, 0.0),
    (6_000_000.0, 0.1), (10_000_000.0, 0.0), (3_500_000.0, 0.0),
]


class _MockGovernor:
    """Same shape as the operator's AdaptiveResourceGovernor snapshot."""

    def __init__(self, mem_util: float | None = 0.25, level: int = 0) -> None:
        self.mem_util = mem_util
        self.level = level
        self.settings = None

    def snapshot(self) -> dict:
        return {"enabled": True, "level": self.level, "memory_utilization": self.mem_util}

    def background_limit(self, base: int) -> int:
        return base


class _GovernorSettings:
    def __init__(self, resume_stable_seconds: float) -> None:
        self.resume_stable_seconds = resume_stable_seconds


def _flips(values: list[int]) -> int:
    return sum(1 for a, b in zip(values, values[1:]) if a != b)


class ReserveHysteresisRuleTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {ENV_FLAG: "1"})
        self._env.start()
        self.now = [100.0]
        self.rs = self._rules()

    def tearDown(self) -> None:
        self._env.stop()

    def _rules(self, **kw) -> ReserveHysteresis:
        return ReserveHysteresis(clock=lambda: self.now[0], **kw)

    def _commit(
        self, key: str, seconds: float, blocks: int, reason: str,
        workers: int = 1, ceiling: int | None = None,
    ) -> HeldReserve:
        return self.rs.commit(
            key, buffer_seconds=seconds, read_ahead_blocks=blocks,
            stream_workers=workers, reason=reason, ceiling_blocks=ceiling,
        )

    def test_the_reserve_deepens_at_once_and_retreats_only_on_confirmed_evidence(self) -> None:
        self.rs = self._rules(retire_dwell_seconds=10.0)
        self._commit("k", 20.0, 10, "balanced")
        self.now[0] += 1.0
        risen = self._commit("k", 36.0, 18, "low_headroom")
        self.assertEqual((risen.read_ahead_blocks, risen.held), (18, False),
                         "under-provisioning costs a stall, so a deeper ask is not delayed")

        self.now[0] += 1.0
        held = self._commit("k", 12.0, 7, "fast_stable_link")
        self.assertEqual((held.read_ahead_blocks, held.transitions), (18, 1))
        self.assertTrue(held.reason.endswith("+held"))
        self.now[0] += 1.0
        self.assertEqual(self._commit("k", 12.0, 7, "fast_stable_link").read_ahead_blocks, 18,
                         "two agreeing samples are still inside the dwell")
        self.now[0] += 9.0
        retired = self._commit("k", 12.0, 7, "fast_stable_link")
        self.assertEqual((retired.read_ahead_blocks, retired.reason), (7, "fast_stable_link"))

    def test_a_signal_that_keeps_changing_its_mind_never_retreats_the_reserve(self) -> None:
        self.rs = self._rules(retire_dwell_seconds=0.0)
        self._commit("k", 40.0, 24, "unstable_link")
        for seconds, blocks in ((12.0, 7), (20.0, 12), (12.0, 7), (20.0, 12), (12.0, 7)):
            self.now[0] += 1.0
            self.assertEqual(self._commit("k", seconds, blocks, "fast_stable_link").read_ahead_blocks, 24)
        self.now[0] += 1.0
        self.assertEqual(self._commit("k", 12.0, 7, "fast_stable_link").read_ahead_blocks, 7,
                         "a settled signal is believed")

    def test_a_retire_waits_for_the_dwell_so_a_flaky_link_keeps_its_reserve(self) -> None:
        self.rs = self._rules(retire_dwell_seconds=15.0)
        self._commit("k", 40.0, 24, "unstable_link")
        for _ in range(3):
            self.now[0] += 1.0
            held = self._commit("k", 12.0, 7, "fast_stable_link")
            self.assertEqual(held.read_ahead_blocks, 24, "retiring inside the dwell re-stalls the link")
            self.assertTrue(held.reason.endswith("+held"))
        # The target has to be held for the dwell itself, not just seen after an old change.
        self.now[0] += 15.0
        retired = self._commit("k", 12.0, 7, "fast_stable_link")
        self.assertEqual((retired.read_ahead_blocks, retired.reason), (7, "fast_stable_link"))

    def test_the_dead_band_absorbs_small_bitrate_changes(self) -> None:
        self.rs = self._rules(retire_dwell_seconds=0.0)
        self._commit("k", 20.0, 12, "balanced")
        self.now[0] += 1.0
        held = self._commit("k", 21.5, 13, "balanced")
        self.assertEqual((held.read_ahead_blocks, held.transitions), (12, 0))
        self.now[0] += 1.0
        self.assertEqual(self._commit("k", 26.0, 16, "balanced").read_ahead_blocks, 16)

    def test_the_resource_ceiling_wins_at_once_in_both_directions(self) -> None:
        self.rs = self._rules(retire_dwell_seconds=15.0)
        self._commit("k", 40.0, 24, "unstable_link")
        self.now[0] += 1.0
        squeezed = self._commit("k", 8.0, 4, "memory_pressure", workers=2, ceiling=2)
        self.assertEqual((squeezed.read_ahead_blocks, squeezed.buffer_seconds), (2, 4.0))

        # One block is always affordable: the ceiling may shrink the window, never starve it.
        self.now[0] += 1.0
        starved = self._commit("k", 8.0, 4, "balanced", ceiling=0)
        self.assertEqual(starved.read_ahead_blocks, 1)
        self.assertLess(starved.buffer_seconds, 8.0)

    def test_memory_pressure_retires_without_waiting_for_the_dwell(self) -> None:
        self.rs = self._rules(retire_dwell_seconds=600.0)
        self._commit("k", 40.0, 24, "unstable_link", workers=4)
        for _ in range(2):
            self.now[0] += 1.0
            self.assertEqual(self._commit("k", 20.0, 12, "balanced", workers=4).read_ahead_blocks, 24)
        self.now[0] += 1.0
        forced = self._commit("k", 8.0, 4, "memory_pressure", workers=2)
        self.assertEqual((forced.read_ahead_blocks, forced.stream_workers), (4, 2))
        self.assertEqual(forced.transitions, 1)

    def test_the_workers_count_commits_with_the_window(self) -> None:
        self.rs = self._rules(retire_dwell_seconds=20.0)
        self._commit("k", 20.0, 10, "balanced", workers=1)
        self.now[0] += 1.0
        risen = self._commit("k", 36.0, 18, "low_headroom", workers=4)
        self.assertEqual((risen.read_ahead_blocks, risen.stream_workers), (18, 4))
        for _ in range(2):
            self.now[0] += 1.0
            held = self._commit("k", 12.0, 7, "fast_stable_link", workers=1)
        self.assertEqual((held.read_ahead_blocks, held.stream_workers), (18, 4),
                         "a held reserve must not leak the unconfirmed worker count")

    def test_an_unchanged_window_does_not_pin_the_worker_count(self) -> None:
        # soak-ab 11:02-14:03, arm ON: committed workers diverged from the plan in 30143 of
        # 42200 samples while the committed blocks matched in 42029 of them, and ON was the
        # only arm with hung reads.  The dwell protects bytes; it must not hold concurrency.
        self.rs = self._rules(retire_dwell_seconds=600.0)
        self._commit("k", 20.0, 8, "balanced", workers=2)
        for _ in range(3):
            self.now[0] += 1.0
            held = self._commit("k", 20.0, 8, "memory_pressure", workers=1)
            self.assertEqual(held.read_ahead_blocks, 8)
            self.assertTrue(held.held)
            self.assertEqual(held.stream_workers, 1,
                             "a sample that asks for fewer workers at the same window is obeyed")
            self.assertEqual(self.rs.peek("k").stream_workers, 1)
        self.now[0] += 1.0
        self.assertEqual(
            self._commit("k", 20.0, 8, "balanced", workers=2).stream_workers, 2,
            "without a deeper window the committed count still follows the sample up",
        )

    def test_the_kill_switch_replays_the_instantaneous_sample(self) -> None:
        self.rs = self._rules(enabled=False)
        samples = [
            (40.0, 24, "unstable_link"), (12.0, 7, "fast_stable_link"),
            (20.0, 12, "balanced"), (8.0, 4, "memory_pressure"),
        ]
        got = [self._commit("k", s, b, r) for s, b, r in samples]
        self.assertEqual([(g.buffer_seconds, g.read_ahead_blocks) for g in got],
                         [(40.0, 24), (12.0, 7), (20.0, 12), (8.0, 4)])
        self.assertTrue(all(not g.held for g in got))

    def test_the_flag_is_read_from_the_environment_like_the_resource_governor(self) -> None:
        for raw, expected in (("0", False), ("off", False), ("false", False), ("1", True),
                              ("", False)):
            with patch.dict(os.environ, {ENV_FLAG: raw}):
                self.assertEqual(hysteresis_enabled(), expected, raw)
                self.assertEqual(ReserveHysteresis().enabled, expected, raw)
        with patch.dict(os.environ, {}, clear=True):
            # Ships off: the committed reserve only changes with operator consent.
            self.assertFalse(hysteresis_enabled())

    def test_the_dwell_is_inherited_and_keys_are_bounded(self) -> None:
        gov = _MockGovernor()
        gov.settings = _GovernorSettings(4.5)
        self.assertEqual(ReserveHysteresis.from_governor(gov).retire_dwell_seconds, 4.5)
        self.assertEqual(ReserveHysteresis.from_governor(None).retire_dwell_seconds, 15.0)

        bounded = ReserveHysteresis(clock=lambda: self.now[0], max_keys=4)
        for i in range(7):
            bounded.commit(f"k{i}", buffer_seconds=20.0, read_ahead_blocks=10, reason="balanced")
        self.assertIsNone(bounded.peek("k0"))
        self.assertIsNotNone(bounded.peek("k6"))
        self.assertEqual(bounded.diagnostics("k6")["committed_blocks"], 10)
        self.assertEqual(bounded.transitions, 0)

    def test_a_zero_window_and_forget_drop_the_state(self) -> None:
        self.assertEqual(self._commit("k", 20.0, 10, "balanced").read_ahead_blocks, 10)
        off = self.rs.commit("k", buffer_seconds=0.0, read_ahead_blocks=0, reason="disabled")
        self.assertEqual((off.buffer_seconds, off.read_ahead_blocks, off.reason), (0.0, 0, "disabled"))
        self.assertIsNone(self.rs.peek("k"))
        self._commit("k", 20.0, 10, "balanced")
        self.rs.forget("k")
        self.assertIsNone(self.rs.peek("k"))
        self.assertEqual(self.rs.diagnostics("k"), {"enabled": True, "committed": None})


class ManagerReserveCommitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {ENV_FLAG: "1"})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()

    def _mgr(self, governor=None) -> ParallelTelegramStreamManager:
        return ParallelTelegramStreamManager(
            workers=4, global_workers=6, block_size=524288,
            read_ahead_bytes=32 * 1024 * 1024, max_cache_bytes=64 * 1024 * 1024,
            resource_governor=governor or _MockGovernor(),
        )

    def _drive(self, mgr, key, steps, *, bitrate=REAL_MEDIAN_BITRATE):
        """Feed the real planner the flapping link, one committed sample per second."""
        now = [1000.0]
        mgr._reserve._clock = lambda: now[0]
        desired, committed = [], []
        for tp, inst in steps:
            mgr._key_throughput_bps[key] = tp
            mgr._key_instability[key] = inst
            desired.append(mgr.compute_stream_buffer_plan(key=key, bitrate_bps=bitrate))
            committed.append(mgr.committed_stream_buffer_plan(key=key, bitrate_bps=bitrate))
            now[0] += SAMPLE_INTERVAL_S
        return desired, committed

    def test_a_variable_transfer_stops_churning_the_committed_reserve(self) -> None:
        mgr = self._mgr()
        key = "tg:-1001:1:doc"
        desired, committed = self._drive(mgr, key, FLAPPING_LINK)
        raw_blocks = [p.read_ahead_blocks for p in desired]
        held_blocks = [p.read_ahead_blocks for p in committed]

        self.assertGreaterEqual(_flips(raw_blocks), 8, "the instantaneous window must still churn here")
        self.assertLess(_flips(held_blocks), _flips(raw_blocks), "the committed window must not follow")
        self.assertEqual(_flips(held_blocks), 2, "measured: the two deepening steps, no retreat")
        self.assertGreater(max(held_blocks), min(held_blocks), "the reserve still adapts")
        self.assertTrue(all(b >= 1 for b in held_blocks))
        # The commit only ever picks a level the planner actually asked for.
        asked: set[int] = set()
        for want, got in zip(desired, committed):
            asked.add(want.read_ahead_blocks)
            self.assertIn(got.read_ahead_blocks, asked)

    def test_a_recovered_link_does_bring_the_reserve_back_down(self) -> None:
        """Counter-evidence to "sticky means stuck": a sustained recovery retires the depth."""
        mgr = self._mgr()
        key = "tg:-1001:1:doc"
        broken = [(6_000_000.0, 1.0)] * 4
        healed = [(10_000_000.0, 0.0)] * 10
        desired, committed = self._drive(mgr, key, broken + healed)
        held_blocks = [p.read_ahead_blocks for p in committed]

        self.assertEqual(held_blocks[:4], [24, 24, 24, 24], "the broken link keeps its deep window")
        self.assertEqual(held_blocks[-1], 7, "the healed link must not keep paying for it")
        self.assertEqual(_flips(held_blocks), 1, "the depth is retired once, never churned")
        self.assertEqual(mgr._reserve.transitions, 1)
        self.assertEqual(desired[-1].read_ahead_blocks, 7)

    def test_held_samples_are_reported_rather_than_silently_dropped(self) -> None:
        mgr = self._mgr()
        key = "tg:-1001:1:doc"
        desired, committed = self._drive(mgr, key, FLAPPING_LINK)
        held = [p for p in committed if p.reason.endswith("+held")]
        self.assertGreaterEqual(len(held), 4)
        self.assertEqual(mgr._reserve.transitions, _flips([p.read_ahead_blocks for p in committed]))
        self.assertTrue(all(p.buffer_seconds > 0 for p in committed))

        first = next(i for i, p in enumerate(committed) if p.reason.endswith("+held"))
        self.assertEqual(first, 2, "measured: the first retreat is the first held sample")
        self.assertEqual(committed[first].desired_reason, desired[first].reason)
        self.assertEqual(committed[first].read_ahead_blocks, committed[first - 1].read_ahead_blocks,
                         "a held sample keeps the committed depth, not the asked-for one")

    def test_background_reads_are_not_resized_and_the_cache_budget_clamps_the_reserve(self) -> None:
        mgr = self._mgr()
        key = "tg:-1001:1:doc"
        raw = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=8_000_000, background=True)
        committed = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=8_000_000, background=True)
        self.assertEqual((committed.reason, committed.read_ahead_blocks),
                         ("background", raw.read_ahead_blocks))
        self.assertIsNone(mgr._reserve.peek(key))

        mgr._reserved_inflight_bytes = 63 * 1024 * 1024
        ceiling = mgr._reserve_ceiling_blocks()
        self.assertLessEqual(ceiling, 2)
        for _ in range(3):
            squeezed = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=8_000_000)
            self.assertLessEqual(squeezed.read_ahead_blocks, ceiling)
            self.assertGreaterEqual(squeezed.read_ahead_blocks, 1)

    def test_a_reserve_is_per_file_and_follows_the_item_under_watch(self) -> None:
        mgr = self._mgr()
        idle_key, active_key = "tg:-1001:1:doc", "tg:-1001:2:doc"
        mgr.note_playback_item(idle_key, 8_000_000)
        mgr.note_playback_item(active_key, 1_000_000)
        mgr._key_instability[active_key] = 1.2
        plan = mgr.committed_stream_buffer_plan(key=active_key, bitrate_bps=1_000_000)
        self.assertEqual((plan.buffer_seconds, plan.reason), (40.0, "unstable_link"))
        self.assertEqual(mgr._reserve.peek(active_key).read_ahead_blocks, plan.read_ahead_blocks)
        self.assertIsNone(mgr._reserve.peek(idle_key), "an unwatched file must not hold a reserve")

    def test_advice_answers_for_the_watched_item_instead_of_a_frozen_default(self) -> None:
        mgr = self._mgr()
        key = "tg:-1001:7:doc"
        mgr.note_playback_item(key, 8_000_000)
        mgr._key_instability[key] = 1.0
        mgr._viewing_streams[key] = 1
        advice = mgr.get_adaptive_advice()
        frozen = mgr.compute_stream_buffer_plan()  # what the keyless endpoint used to return

        self.assertEqual((frozen.buffer_seconds, frozen.reason), (16.0, "default"))
        self.assertTrue(advice["reserve_for_active_item"])
        self.assertEqual(advice["target_buffer_seconds"], 40.0)
        self.assertEqual(advice["recommended_profile"], "large")
        self.assertEqual(advice["desired_buffer_seconds"], 40.0)
        self.assertFalse(advice["reserve_held"])
        self.assertEqual(advice["cancelled_post_seek_bytes"], 0)
        self.assertEqual(advice["abandoned_cancel_bytes"], 0)

    def test_advice_holds_the_client_window_until_the_reserve_moves(self) -> None:
        """The advice a client acts on is the committed reserve, not the latest sample."""
        mgr = self._mgr()
        key = "tg:-1001:9:doc"
        now = [500.0]
        mgr._reserve._clock = lambda: now[0]
        mgr.note_playback_item(key, REAL_MEDIAN_BITRATE)
        mgr._key_throughput_bps[key] = 3_500_000.0
        mgr._key_instability[key] = 1.0
        mgr._viewing_streams[key] = 1

        deep = mgr.get_adaptive_advice()
        self.assertEqual((deep["target_buffer_seconds"], deep["recommended_profile"]), (40.0, "large"))
        self.assertTrue(deep["reserve_for_active_item"])
        self.assertFalse(deep["reserve_held"])

        now[0] += 1.0  # the link recovers: headroom returns and the flapping stops
        mgr._key_throughput_bps[key] = 10_000_000.0
        mgr._key_instability[key] = 0.0
        held = mgr.get_adaptive_advice()
        self.assertTrue(held["reserve_held"], "one recovered sample must not shrink the client window")
        self.assertEqual(held["desired_buffer_seconds"], 12.0)
        self.assertEqual(held["target_buffer_seconds"], 40.0)
        self.assertEqual(held["recommended_profile"], "large")

        now[0] += mgr._reserve.retire_dwell_seconds
        healed = mgr.get_adaptive_advice()
        self.assertFalse(healed["reserve_held"], "an agreed, settled signal is believed")
        self.assertEqual(healed["target_buffer_seconds"], 12.0)
        self.assertEqual(healed["recommended_profile"], "fast_start")
        self.assertEqual(healed["reserve_transitions"], 1)

    def test_a_memory_signal_reaches_the_profile_through_the_desired_reason(self) -> None:
        mgr = self._mgr()
        key = "tg:-1001:8:doc"
        mgr.note_playback_item(key, REAL_MEDIAN_BITRATE)
        mgr._viewing_streams[key] = 1
        mgr.get_adaptive_advice()  # prime a deep reserve
        gov = _MockGovernor(mem_util=0.95)
        mgr.resource_governor = gov
        advice = mgr.get_adaptive_advice()
        self.assertEqual(advice["recommended_profile"], "low_memory")
        self.assertEqual(advice["reason"], "memory_pressure")
        self.assertLessEqual(advice["target_buffer_seconds"], 8.0)

    def test_the_kill_switch_reproduces_the_previous_numbers_exactly(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "0"}):
            mgr = self._mgr()
            self.assertFalse(mgr._reserve.enabled)
            key = "tg:-1001:1:doc"
            desired, committed = self._drive(mgr, key, FLAPPING_LINK)
            for want, got in zip(desired, committed):
                self.assertEqual((got.buffer_seconds, got.read_ahead_blocks, got.stream_workers),
                                 (want.buffer_seconds, want.read_ahead_blocks, want.stream_workers))
                self.assertEqual(got.reason, want.reason)
            self.assertFalse(mgr.get_adaptive_advice()["reserve_held"])


class StreamCancelAttributionTest(unittest.IsolatedAsyncioTestCase):
    """Streaming against a stub fetch: no network, no media, no provider."""

    def setUp(self) -> None:
        get_transfer_metrics().reset()
        self._env = patch.dict(os.environ, {ENV_FLAG: "1"})
        self._env.start()
        self.mgr = ParallelTelegramStreamManager(
            workers=3, global_workers=6, block_size=1024,
            read_ahead_bytes=8192, max_cache_bytes=65536,
            resource_governor=_MockGovernor(),
        )
        self.total = 64 * 1024
        self.started: list[int] = []
        self.release = asyncio.Event()

    def tearDown(self) -> None:
        self._env.stop()

    async def _fetch(self, offset: int, length: int) -> bytes:
        blk = offset // 1024
        self.started.append(blk)
        get_transfer_metrics().add_provider_payload(length)
        if blk == 0 or blk >= 20:
            return bytes([blk % 256]) * length
        await self.release.wait()
        return bytes([blk % 256]) * length

    def _seek(self, offset_blk: int, session: str, length: int = 1024):
        return self.mgr.stream(
            key="tg:-1001:1:doc", offset=offset_blk * 1024, length=length, total=self.total,
            fetch=self._fetch, bitrate_bps=4_000_000, playback_session_id=session,
        )

    async def test_frequent_seek_repoints_the_window_and_counts_only_superseded_transfer(self) -> None:
        session = "sess_plan15_seek"
        gen_a = self._seek(0, session, length=8 * 1024)
        self.assertEqual(len(await gen_a.__anext__()), 1024)
        await asyncio.sleep(0.05)
        self.assertTrue(any(blk > 0 for blk in self.started), "prefetch must run before the seek")

        before_seek = len(self.started)
        gen_b = self._seek(20, session, length=8 * 1024)
        self.assertEqual(len(await asyncio.wait_for(gen_b.__anext__(), timeout=1.0)), 1024)
        self.assertGreaterEqual(self.mgr._cancelled_post_seek_jobs, 1)
        self.assertGreater(self.mgr._cancelled_post_seek_bytes, 0, "dropped transfer is booked at once")
        self.assertEqual(self.mgr._cancelled_post_seek_bytes % 1024, 0)
        self.assertEqual(self.mgr._abandoned_cancel_bytes, 0, "a seek is not a teardown")
        await asyncio.sleep(0.05)
        self.assertEqual(self.mgr._abandoned_cancel_bytes, 0)

        stale = [blk for blk in self.started[before_seek:] if 0 < blk < 20]
        self.assertEqual(stale, [], f"stale prefetch started after the seek: {stale}")
        self.assertEqual(self.mgr._viewing_streams.get("tg:-1001:1:doc"), 2)

        self.release.set()
        for gen in (gen_a, gen_b):
            await gen.aclose()
        await self.mgr.close()

    async def test_a_shared_block_is_never_interrupted_by_another_viewers_seek(self) -> None:
        key = "tg:-1001:1:doc"
        gen_a = self._seek(0, "sess_a", length=8 * 1024)
        await gen_a.__anext__()
        await asyncio.sleep(0.05)

        gen_b = self._seek(1, "sess_b")
        b_reader = asyncio.create_task(gen_b.__anext__())
        await asyncio.sleep(0.05)
        shared = dict(self.mgr._jobs).get((key, 1))
        self.assertIsNotNone(shared, "the second reader must join the same fetch")
        self.assertEqual(len(shared.consumers), 2)

        seeker = self._seek(20, "sess_a", length=2 * 1024)
        try:
            self.assertEqual(len(await asyncio.wait_for(seeker.__anext__(), timeout=1.0)), 1024)
            await asyncio.sleep(0.05)

            self.assertIsNotNone(shared.fetch_task)
            self.assertFalse(shared.fetch_task.cancelled(),
                             "someone else's seek must not interrupt a shared read")
            self.assertIsNone(shared.cancel_reason)
            self.assertEqual(len(dict(self.mgr._jobs).get((key, 1), shared).consumers), 1)
            self.assertGreater(self.mgr._cancelled_post_seek_jobs, 0,
                               "the blocks that only the seeker wanted are still cancelled")

            self.release.set()
            self.assertEqual(len(await asyncio.wait_for(b_reader, timeout=1.0)), 1024)
            self.assertEqual(len(await asyncio.wait_for(seeker.__anext__(), timeout=1.0)), 1024)
        finally:
            b_reader.cancel()
            self.release.set()
            for gen in (gen_a, gen_b, seeker):
                await gen.aclose()
            await self.mgr.close()

    async def test_teardown_and_disconnect_bytes_are_not_reported_as_seek_savings(self) -> None:
        gen = self._seek(0, "sess_teardown", length=8 * 1024)
        await gen.__anext__()
        await asyncio.sleep(0.05)
        await gen.aclose()  # the client went away; no seek happened at all
        await asyncio.sleep(0.05)  # the cancelled fetch tasks book their own dropped bytes

        self.assertEqual(self.mgr._cancelled_post_seek_jobs, 0)
        self.assertEqual(self.mgr._cancelled_post_seek_bytes, 0)
        self.assertGreater(self.mgr._abandoned_cancel_bytes, 0)
        advice = self.mgr.get_adaptive_advice()
        self.assertEqual(advice["cancelled_post_seek_bytes"], 0)
        self.assertEqual(advice["abandoned_cancel_bytes"], self.mgr._abandoned_cancel_bytes)
        self.assertEqual(advice["cancelled_post_seek_jobs"], 0)

        self.release.set()
        await self.mgr.close()

    async def test_repeated_seeking_holds_one_reserve_and_leaves_nothing_when_the_viewer_goes(self) -> None:
        key = "tg:-1001:1:doc"
        self.release.set()  # every block completes at once; this test watches the reserve
        for blk in (0, 4, 9, 14, 19):
            gen = self._seek(blk, "sess_reserve", length=2 * 1024)
            self.assertEqual(len(await asyncio.wait_for(gen.__anext__(), timeout=1.0)), 1024)
            await gen.aclose()

        state = self.mgr._reserve.peek(key)
        self.assertIsNotNone(state)
        self.assertGreaterEqual(state.read_ahead_blocks, 1)
        self.assertLessEqual(state.read_ahead_blocks, self.mgr._reserve_ceiling_blocks())
        self.assertIsNone(self.mgr._viewing_streams.get(key), "the viewer left")
        self.assertEqual(self.mgr._key_bitrate_bps.get(key), 4_000_000)

        bg = self.mgr.stream(key="tg:-1001:2:doc", offset=0, length=1024, total=self.total,
                             fetch=self._fetch, bitrate_bps=8_000_000, background=True)
        self.assertEqual(len(await asyncio.wait_for(bg.__anext__(), timeout=1.0)), 1024)
        self.assertIsNone(self.mgr._reserve.peek("tg:-1001:2:doc"))
        self.assertIsNone(self.mgr._viewing_streams.get("tg:-1001:2:doc"))
        await bg.aclose()
        await self.mgr.close()


if __name__ == "__main__":
    unittest.main()
