"""Edge tests for the committed reserve: bitrate oscillation and short clips.

Night2912 bufedge, built on the bufferab A/B harness (which never finished) and the tvqa
review of the client side.  Deterministic throughout: an injected hysteresis clock, the
transfer signals written the way ``_record_block_rate_locked`` leaves them, no network, no
database, no media, no wall-clock assertions.

Three questions, in the order the predecessor work left them:

* does an oscillating bitrate signal make the committed reserve oscillate with it, and does
  the retreat still happen once the signal settles (sticky must not mean stuck);
* do the mode boundaries themselves hold: the headroom/instability gates of
  ``buffer_evidence.reserve_window`` (``_target_buffer_params`` until adapt40 moved the ladder),
  and the ``fast_start``/``standard``/``large`` edges of the advice
  profile, which is the number a client sizes its own buffer from;
* does one file's hold survive the workload a short-clip catalogue actually produces, i.e.
  hundreds of distinct stream keys in a session against a registry bounded at 128.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import patch

from resolver.buffer_hysteresis import ReserveHysteresis
from resolver.telegram_stream import ParallelTelegramStreamManager

ENV_FLAG = "PLAYBACK_BUFFER_HYSTERESIS_ENABLED"
# p50 bitrate of the real 72 h playback population (raport-probe72-recovery-2712 §4).
MEDIAN_BITRATE = 2_420_000
BLOCK = 512 * 1024
# stream() refreshes the plan every fourth block, ~7 s of media at the median bitrate.
SAMPLE_S = 7.0
# A short clip of the kind a channel catalogue is full of: fewer blocks than the
# shallowest adaptive window, so the reserve is deeper than the whole item.
SHORT_CLIP_S = 30.0
# A reported bitrate walking across every mode boundary and back, as a quality switch or a
# re-scanned item does.
OSCILLATING_BITRATE = [1_200_000, 8_000_000, 2_400_000, 6_000_000, 1_400_000, 9_000_000]


def _flips(values) -> int:
    return sum(1 for a, b in zip(values, values[1:]) if a != b)


class _StubGovernor:
    """Same shape as the operator's AdaptiveResourceGovernor, with a fixed dwell."""

    def __init__(self, mem_util: float = 0.25, resume_stable_seconds: float = 15.0) -> None:
        self.settings = _GovernorSettings(resume_stable_seconds)
        self.mem_util = mem_util

    def snapshot(self) -> dict:
        return {"enabled": False, "level": 0, "memory_utilization": self.mem_util}

    def background_limit(self, base: int) -> int:
        return base


class _GovernorSettings:
    def __init__(self, resume_stable_seconds: float) -> None:
        self.resume_stable_seconds = resume_stable_seconds


def _clocked(mem_util: float = 0.25, start: float = 1000.0):
    """Manager whose hysteresis clock is a list the test advances by hand."""
    mgr = ParallelTelegramStreamManager(
        workers=4, global_workers=6, block_size=BLOCK,
        read_ahead_bytes=16 * 1024 * 1024, max_cache_bytes=128 * 1024 * 1024,
        resource_governor=_StubGovernor(mem_util),
    )
    now = [start]
    mgr._reserve._clock = lambda: now[0]
    return mgr, now


def _signal(mgr, key: str, throughput_bps: float, instability: float = 0.0) -> None:
    """What the transfer path would have recorded after serving this key."""
    mgr._key_throughput_bps[key] = throughput_bps
    mgr._key_instability[key] = instability


class BitrateOscillationTest(unittest.TestCase):
    """The reserve is counted in blocks; the bitrate is what converts them to seconds."""

    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {ENV_FLAG: "1"})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()

    def test_an_oscillating_bitrate_does_not_oscillate_the_committed_blocks(self) -> None:
        mgr, now = _clocked()
        desired, committed, reasons = [], [], []
        for i in range(30):
            bitrate = OSCILLATING_BITRATE[i % len(OSCILLATING_BITRATE)]
            _signal(mgr, "vbr", 5_000_000.0)
            want = mgr.compute_stream_buffer_plan(key="vbr", bitrate_bps=bitrate)
            held = mgr.committed_stream_buffer_plan(key="vbr", bitrate_bps=bitrate)
            desired.append(want.read_ahead_blocks)
            committed.append(held.read_ahead_blocks)
            reasons.append(want.reason)
            now[0] += SAMPLE_S

        self.assertGreaterEqual(_flips(desired), 20, "the sample itself must actually oscillate")
        self.assertLessEqual(_flips(committed), 2, "the committed reserve has to damp the sample")
        # The ratchet is the documented asymmetry: one deep sample is believed at once.
        self.assertEqual(max(committed), max(desired))
        self.assertIn("low_headroom", reasons)

    def test_the_reserve_still_retreats_once_the_bitrate_stops_oscillating(self) -> None:
        """Counter-evidence to "sticky means stuck": a settled item retires the depth."""
        mgr, now = _clocked()
        deep_blocks = 0
        for i in range(30):
            bitrate = OSCILLATING_BITRATE[i % len(OSCILLATING_BITRATE)]
            _signal(mgr, "vbr", 5_000_000.0)
            deep_blocks = mgr.committed_stream_buffer_plan(
                key="vbr", bitrate_bps=bitrate).read_ahead_blocks
            now[0] += SAMPLE_S
        self.assertEqual(deep_blocks, 32, "the 9 Mbps sample is what the reserve is holding")

        retreated = None
        for i in range(12):                       # the item settles on its real (low) bitrate
            _signal(mgr, "vbr", 5_000_000.0)
            held = mgr.committed_stream_buffer_plan(key="vbr", bitrate_bps=1_200_000)
            now[0] += SAMPLE_S
            if held.read_ahead_blocks < deep_blocks:
                retreated = (i, held.read_ahead_blocks, held.buffer_seconds)
                break

        self.assertIsNotNone(retreated, "a settled signal must bring the reserve back down")
        index, blocks, seconds = retreated
        # Two sightings of the shallower target plus the full dwell, never a single sample.
        self.assertGreaterEqual(index, 2)
        self.assertEqual((blocks, seconds), (4, 12.0))
        self.assertEqual(_flips([blocks]), 0)

    def test_the_dead_band_absorbs_a_bitrate_ripple_that_keeps_the_same_window(self) -> None:
        now = [100.0]
        rs = ReserveHysteresis(clock=lambda: now[0], max_keys=8)
        first = rs.commit("f", buffer_seconds=20.0, read_ahead_blocks=12, reason="balanced",
                          now=now[0])
        now[0] += 30.0
        # 21.5 s for the same 12 blocks sits inside max(2.0, 0.10 * 20.0).
        second = rs.commit("f", buffer_seconds=21.5, read_ahead_blocks=12, reason="balanced",
                           now=now[0])
        self.assertEqual((first.read_ahead_blocks, first.buffer_seconds), (12, 20.0))
        self.assertTrue(second.held)
        self.assertEqual(second.buffer_seconds, 20.0, "a ripple must not restate the client window")

    def test_dither_on_a_mode_threshold_leaves_the_committed_window_alone(self) -> None:
        """Throughput sampled right at the ``fast_stable_link`` edge (headroom 4.0)."""
        mgr, now = _clocked()
        desired, committed, committed_seconds = [], [], []
        for i in range(24):
            headroom = 4.0 if i % 2 else 3.95
            _signal(mgr, "edge", headroom * MEDIAN_BITRATE)
            want = mgr.compute_stream_buffer_plan(key="edge", bitrate_bps=MEDIAN_BITRATE)
            held = mgr.committed_stream_buffer_plan(key="edge", bitrate_bps=MEDIAN_BITRATE)
            desired.append(want.read_ahead_blocks)
            committed.append(held.read_ahead_blocks)
            committed_seconds.append(held.buffer_seconds)
            now[0] += SAMPLE_S

        self.assertEqual(set(desired), {7, 10}, "the sample must straddle the threshold")
        self.assertEqual(set(committed), {10}, "a threshold dither must not resize the reserve")
        self.assertEqual(set(committed_seconds), {16.0})

    def test_every_mode_boundary_advertises_seconds_the_reserved_blocks_cover(self) -> None:
        """``target_buffer_seconds`` is the number a client sizes its own buffer from, so the
        blocks the server actually reserves have to cover it at the bitrate of the sample."""
        mgr, now = _clocked()
        corners = [
            ("unstable_link", 6_000_000.0, 0.9),      # instability gate, headroom aside
            ("low_headroom", 1.4 * MEDIAN_BITRATE, 0.0),   # headroom < 1.6
            ("stable_link", 2.6 * MEDIAN_BITRATE, 0.0),    # headroom >= 2.5
            ("fast_stable_link", 4.5 * MEDIAN_BITRATE, 0.0),  # headroom >= 4.0
            ("balanced", 1.9 * MEDIAN_BITRATE, 0.5),       # no gate holds
        ]
        for reason, throughput, instability in corners:
            key = f"corner:{reason}"
            _signal(mgr, key, throughput, instability)
            mgr.note_playback_item(key, MEDIAN_BITRATE)
            plan = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
            self.assertEqual(plan.reason, reason)
            held = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
            one_block_s = BLOCK * 8.0 / MEDIAN_BITRATE
            covered = held.read_ahead_blocks * one_block_s
            self.assertLessEqual(
                held.buffer_seconds, covered + one_block_s,
                f"{reason}: advertises {held.buffer_seconds}s but holds {covered:.1f}s")
            now[0] += SAMPLE_S


class AdviceProfileBoundaryTest(unittest.TestCase):
    """The advice payload is a mode switch for the client; its edges must not be jittery."""

    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {ENV_FLAG: "1"})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()

    def _watching(self, mgr, key: str, bitrate: int = MEDIAN_BITRATE) -> None:
        """A live viewer on this film, which is what makes the answer the committed one."""
        mgr.note_playback_item(key, bitrate)
        mgr._viewing_streams[key] = 1

    def test_the_recommended_profile_does_not_churn_with_the_link(self) -> None:
        mgr, now = _clocked()
        key = "tg:-1001:11:doc"
        self._watching(mgr, key)
        seen = []
        for i in range(14):                       # fast link, then a hard drop, then back
            headroom = 4.5 if i < 5 else (1.2 if i < 9 else 4.5)
            _signal(mgr, key, headroom * MEDIAN_BITRATE)
            for _ in range(3):                    # stream refresh plus capability polls
                advice = mgr.get_adaptive_advice()
                seen.append((advice["recommended_profile"], advice["target_buffer_seconds"]))
                now[0] += 0.5
            now[0] += SAMPLE_S

        profiles = [p for p, _ in seen]
        self.assertIn("fast_start", profiles)
        self.assertIn("large", profiles)
        self.assertLessEqual(_flips(profiles), 2, f"the client mode churned: {profiles}")
        # A profile is a mode, so its edges have to be the reserve's edges, not the sample's.
        for profile, seconds in seen:
            if profile == "large":
                self.assertGreaterEqual(seconds, 30.0)
            elif profile == "fast_start":
                self.assertLessEqual(seconds, 12.0)
            else:
                self.assertTrue(12.0 < seconds < 30.0, seconds)

    def test_an_unknown_bitrate_asks_for_the_widest_window_of_any_mode(self) -> None:
        """Measured cost of the switch, so it can be weighed against it: with no bitrate signal
        the plan keeps the pre-feature default (all of ``read_ahead_bytes``), which is deeper
        than any adaptive mode at the median bitrate."""
        mgr, _now = _clocked()
        key = "tg:-1001:12:doc"
        _signal(mgr, key, 5_000_000.0)
        unknown = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=None)
        known = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        widest = max(
            mgr.compute_stream_buffer_plan(
                key=f"q:{i}", bitrate_bps=MEDIAN_BITRATE).read_ahead_blocks
            for i, (tp, inst) in enumerate([(6_000_000.0, 0.9), (1_500_000.0, 0.0),
                                            (2_500_000.0, 0.0), (4_000_000.0, 0.0)]))
        self.assertEqual(unknown.reason, "default")
        self.assertGreater(unknown.read_ahead_blocks, widest)
        self.assertLess(known.read_ahead_blocks, unknown.read_ahead_blocks)


class ShortClipRegistryTest(unittest.TestCase):
    """A short-clip catalogue produces one reserve key per item, and they keep coming."""

    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {ENV_FLAG: "1"})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()

    def _churn(self, mgr, now, live_key: str, clips: int) -> list:
        """``clips`` items opened and played out: one committed sample each, while the film the
        viewer is still on keeps refreshing the way every fourth block makes it do.

        Returns the clip indices at which the live film had no committed hold left to keep.
        """
        lost = []
        for i in range(clips):
            key = f"tg:c:m{i}:9000000"
            mgr.note_playback_item(key, MEDIAN_BITRATE)
            _signal(mgr, key, 5_000_000.0)
            mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
            now[0] += 0.5
            if mgr._reserve.peek(live_key) is None:
                lost.append(i)
            _signal(mgr, live_key, 8_000_000.0)
            mgr.committed_stream_buffer_plan(key=live_key, bitrate_bps=OSCILLATING_BITRATE[1])
            now[0] += 0.5
        return lost

    def _deep_live(self, mgr, now, live_key: str) -> int:
        _signal(mgr, live_key, 8_000_000.0)
        mgr.note_playback_item(live_key, OSCILLATING_BITRATE[1])
        blocks = 0
        for _ in range(6):
            blocks = mgr.committed_stream_buffer_plan(
                key=live_key, bitrate_bps=OSCILLATING_BITRATE[1]).read_ahead_blocks
            now[0] += SAMPLE_S
        return blocks

    def test_a_live_hold_survives_the_key_churn_of_a_short_clip_session(self) -> None:
        mgr, now = _clocked()
        live = "tg:live:7:90000000"
        deep = self._deep_live(mgr, now, live)
        self.assertEqual(deep, 32, "the live film holds the 8 Mbps window")

        lost = self._churn(mgr, now, live, clips=200)

        self.assertEqual(
            lost, [],
            "the registry gave up the hold of the film being watched (every pass of the "
            f"bound discards one): first at clip {lost[:1]}, state {mgr._reserve.aggregate()}",
        )
        diag = mgr._reserve.diagnostics(live)
        self.assertEqual(diag["committed_blocks"], deep)
        self.assertGreater(diag["holds"], 100, "the evidence the dwell accumulates must not reset")
        # The victim of the bound has to be a film that stopped being watched.
        self.assertIsNone(mgr._reserve.peek("tg:c:m0:9000000"))
        self.assertEqual(mgr._reserve.aggregate()["deepest_file_blocks"], deep)

    def test_the_eviction_victim_is_the_stale_hold_not_a_recent_one(self) -> None:
        now = [100.0]
        rs = ReserveHysteresis(clock=lambda: now[0], max_keys=4)
        for i in range(4):
            rs.commit(f"old{i}", buffer_seconds=20.0, read_ahead_blocks=10, reason="balanced",
                      now=now[0])
            now[0] += 1.0
        # ``old0`` is the oldest *inserted* but the least recently committed.
        rs.commit("old0", buffer_seconds=20.0, read_ahead_blocks=10, reason="balanced",
                  now=now[0])
        now[0] += 1.0
        rs.commit("new", buffer_seconds=20.0, read_ahead_blocks=10, reason="balanced", now=now[0])
        self.assertIsNotNone(rs.peek("old0"), "a hold that was just used must not be the victim")
        self.assertIsNone(rs.peek("old1"), "the stale hold is the one that should go")

    def test_a_reserve_registry_stays_bounded_under_hundreds_of_short_clips(self) -> None:
        """The bound is a registry, not a memory: what it keeps has to be the recent holds."""
        mgr, now = _clocked()
        live = "tg:live:7:90000000"
        self._deep_live(mgr, now, live)
        lost = self._churn(mgr, now, live, clips=400)
        agg = mgr._reserve.aggregate()
        self.assertEqual(lost, [], "a watched film must not be recycled inside the bound")
        self.assertLessEqual(agg["tracked_keys"], 128)
        self.assertIsNotNone(mgr._reserve.peek(live))
        self.assertTrue(mgr._reserve.peek("tg:c:m399:9000000") is not None,
                        "the most recent clip is the one a resume would still ask about")
        # Every kept hold is now one of the last 128 items, so the sum the operator is shown
        # describes recent films rather than everything that streamed since the process started.
        self.assertEqual(agg["deepest_file_blocks"], 32)
        self.assertLessEqual(agg["committed_blocks"], 128 * agg["deepest_file_blocks"])

    def test_a_short_clip_streams_inside_its_own_length_with_the_reserve_deep(self) -> None:
        """The window may advertise more seconds than the clip lasts; the bytes must not."""
        mgr, _now = _clocked()
        key = "tg:short:1:1000000"
        total = int(SHORT_CLIP_S * MEDIAN_BITRATE / 8.0)
        _signal(mgr, key, 1.4 * MEDIAN_BITRATE)   # low headroom, so the deepest mode is asked for
        fetched: list[int] = []

        async def fetch(offset: int, length: int) -> bytes:
            fetched.append(offset)
            return b"\0" * length

        plan = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        self.assertGreater(plan.buffer_seconds, SHORT_CLIP_S,
                           "the window has to outlast the clip for the clamp to mean anything")
        self.assertGreater(plan.read_ahead_blocks, max(1, total // BLOCK),
                           "the reserve must be deeper than the whole clip")

        async def drive() -> int:
            served = 0
            async for chunk in mgr.stream(key, 0, None, total, fetch, job_key="v",
                                          account_id="a", bitrate_bps=MEDIAN_BITRATE):
                served += len(chunk)
            return served

        loop = asyncio.new_event_loop()
        try:
            served = loop.run_until_complete(drive())
        finally:
            loop.close()
        self.assertEqual(served, total)
        self.assertLessEqual(max(fetched), total - 1, "a trip started past the end of the clip")
        self.assertLessEqual(len(fetched), total // BLOCK + 1, "the clip was fetched more than once")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
