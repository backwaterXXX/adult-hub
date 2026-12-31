"""adapt40: what the adaptive window may believe about bitrate and delivery.

The policy lives in ``resolver/buffer_evidence.py`` as a pure function of its inputs, so most of
this file drives every gate without a provider, a database, a socket or a clock it does not own:

* the released ladder's numbers, unchanged, for evidence that is believed;
* a declared bitrate outside anything this catalogue occupies, and one that delivered blocks
  contradict;
* a reading nobody has renewed -- the process average of a backend that sat idle for an hour;
* a reading whose last sample is far from its own mean, i.e. a swinging link called "fast".

The gate has one direction: it withholds permission to shrink the window below the shipped middle
setting, and never deepens past the released plan, never raises a limit, never touches the ceiling,
the reservation budget, the block lifetime or the scanner.

Runs in two places.  Under CI, the whole file.  Offline under ``testguard``, the policy classes
only: that runner stages this test and ``buffer_evidence.py`` flat into a read-only tree with no
network and no project package, so ``resolver.telegram_stream`` is not importable there and the
manager class is skipped rather than faked.

    .venv/bin/python -B -m unittest tests.test_adapt40_evidence_gate -v
    ./testguard/testguard.sh tests/test_adapt40_evidence_gate.py resolver/buffer_evidence.py
"""
from __future__ import annotations

import os
import types
import unittest

os.environ.setdefault("DATABASE_URL", "")

try:  # repo layout: the policy as shipped, inside the package
    from resolver.buffer_evidence import (
        BITRATE_CONTRADICTED,
        BITRATE_IMPLAUSIBLE,
        MAX_RATE_AGE_SECONDS,
        RATE_UNPROVEN,
        SampleRecord,
        assess_source_evidence,
        plausible_bitrate,
        reserve_window,
    )

    _REPO_PACKAGE = True
except ImportError:  # testguard: the same file staged flat next to this test
    from buffer_evidence import (
        BITRATE_CONTRADICTED,
        BITRATE_IMPLAUSIBLE,
        MAX_RATE_AGE_SECONDS,
        RATE_UNPROVEN,
        SampleRecord,
        assess_source_evidence,
        plausible_bitrate,
        reserve_window,
    )

    _REPO_PACKAGE = False

if _REPO_PACKAGE:  # E402 is allowed in tests/ and this import must stay conditional
    import resolver.telegram_stream as ts
    from resolver.telegram_stream import ParallelTelegramStreamManager

# p50 bitrate of the real 72 h playback population (raport-probe72-recovery-2712 §4).
MEDIAN_BITRATE = 2_420_000
NOW = 10_000.0
BLOCK = 512 * 1024
# The five depths the released plan advertises.  A sixth value is a new policy, not a gate.
SHIPPED_SECONDS = {12.0, 16.0, 20.0, 36.0, 40.0}


def _fresh(samples: int = 3, rate: float = 8_000_000.0, age: float = 1.0) -> SampleRecord:
    record = SampleRecord()
    for _ in range(samples):
        record.note(rate, NOW - age)
    return record


def _evidence(bitrate=MEDIAN_BITRATE, own=None, own_record=None, process=None,
              process_record=None, now=NOW):
    return assess_source_evidence(
        declared_bitrate_bps=bitrate,
        own_rate_bps=own,
        own_record=own_record,
        process_rate_bps=process,
        process_record=process_record,
        now=now,
    )


def _rate_for(mbps: float) -> float:
    return mbps * 1_000_000.0


class PlausibleBitrate(unittest.TestCase):
    def test_only_a_bitrate_this_catalogue_occupies_is_believed(self):
        for raw in (200_000, MEDIAN_BITRATE, 5_450_000, 56_000_000, 100_000_000):
            self.assertEqual(plausible_bitrate(raw), raw)
        # below the floor of any playable item, above what a served document can need at all
        for raw in (None, 0, 1, 199_999, 100_000_001, 500_000_000, 10 ** 12):
            self.assertIsNone(plausible_bitrate(raw))

    def test_a_value_that_is_not_a_number_is_not_a_bitrate(self):
        for raw in ("2400000", float("nan"), float("inf"), -float("inf"), [], {}, b"1"):
            with self.subTest(raw=raw):
                self.assertIsNone(plausible_bitrate(raw))
        self.assertEqual(plausible_bitrate(3.5e6), 3_500_000)

    def test_missing_and_rejected_are_different_answers(self):
        self.assertEqual(_evidence(bitrate=None).bitrate_state, "missing")
        self.assertEqual(_evidence(bitrate=None).untrusted_bitrate_reason(), "default")
        self.assertEqual(_evidence(bitrate=10 ** 12).bitrate_state, BITRATE_IMPLAUSIBLE)
        self.assertEqual(_evidence(bitrate=10 ** 12).untrusted_bitrate_reason(),
                         BITRATE_IMPLAUSIBLE)

    def test_sizing_keeps_the_released_floor_and_prior(self):
        self.assertEqual(_evidence(bitrate=200_000).sizing_bitrate_bps(), 500_000)
        self.assertEqual(_evidence(bitrate=None).sizing_bitrate_bps(), 4_000_000)
        self.assertEqual(_evidence(bitrate=MEDIAN_BITRATE).sizing_bitrate_bps(), MEDIAN_BITRATE)


    def test_a_nan_bitrate_is_no_longer_cast_to_an_integer(self):
        # The released plan reached ``int(bitrate_bps or 4_000_000)`` with the nan still in it,
        # which raised out of ``compute_stream_buffer_plan`` and took the advice route with it.
        for declared in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(declared=declared):
                ev = _evidence(bitrate=declared, own=_rate_for(40))
                self.assertEqual(ev.bitrate_state, "missing")
                self.assertEqual(ev.untrusted_bitrate_reason(), "default")
                self.assertEqual(reserve_window(ev, instability=0.0, workers=4).reason, "balanced")


class SampleBookkeeping(unittest.TestCase):
    def test_only_a_real_rate_is_a_sample(self):
        record = SampleRecord()
        self.assertEqual(record.samples, 0)
        self.assertFalse(record.corroborated)
        self.assertIsNone(record.age_seconds(NOW))
        for junk in (0, -1, None, float("nan"), float("inf"), "8000000", {}):
            record.note(junk, NOW)
        self.assertEqual(record.samples, 0)
        self.assertIsNone(record.last_rate_bps)
        record.note(8_000_000.0, NOW - 5.0)
        self.assertEqual((record.samples, record.last_rate_bps), (1, 8_000_000.0))
        self.assertAlmostEqual(record.age_seconds(NOW), 5.0)

    def test_the_age_boundary_is_the_boundary_the_policy_uses(self):
        record = _fresh(age=1.0)  # the last note landed one second before NOW
        edge = NOW - 1.0 + MAX_RATE_AGE_SECONDS
        self.assertTrue(record.is_fresh(edge))
        self.assertFalse(record.is_fresh(edge + 0.001))


class UnbelievedBitrate(unittest.TestCase):
    def test_an_absurd_declaration_is_not_sized_from_in_either_direction(self):
        # 1000x too small (a duration read as milliseconds) starves the reserve to one block;
        # 1000x too large pins it to the ceiling with every worker on it.
        for declared in (2_420, 10 ** 12):
            with self.subTest(declared=declared):
                ev = _evidence(bitrate=declared, own=_rate_for(80), own_record=_fresh())
                self.assertIsNone(ev.bitrate_bps)
                self.assertEqual(ev.bitrate_state, BITRATE_IMPLAUSIBLE)
                self.assertFalse(ev.can_relax)
                self.assertIsNone(ev.headroom())
                window = reserve_window(ev, instability=0.0, workers=4)
                self.assertEqual((window.buffer_seconds, window.stream_workers), (20.0, 4))
                self.assertEqual(window.reason, "balanced")

    def test_delivery_that_contradicts_the_declaration_doubts_the_declaration(self):
        ev = _evidence(bitrate=1_000_000, own=_rate_for(4000), own_record=_fresh(samples=2))
        self.assertEqual(ev.bitrate_state, BITRATE_CONTRADICTED)
        self.assertIsNone(ev.bitrate_bps)
        self.assertEqual(reserve_window(ev, instability=0.0, workers=4).reason, "balanced")

    def test_an_out_of_range_declaration_is_caught_before_reconciliation(self):
        # a declared 4 Gbps (a duration read as milliseconds) on a link that delivered 2 Mbps
        ev = _evidence(bitrate=4_000_000_000, own=_rate_for(2), own_record=_fresh(samples=5))
        self.assertEqual(ev.bitrate_state, BITRATE_IMPLAUSIBLE)

    def test_a_single_sample_is_not_enough_to_call_a_bitrate_a_fault(self):
        own = _rate_for(4000)
        ev = _evidence(bitrate=1_000_000, own=own, own_record=_fresh(samples=1, rate=own))
        self.assertEqual(ev.bitrate_state, "declared")
        self.assertEqual(ev.samples, 1)
        self.assertTrue(ev.can_relax)

    def test_two_orders_of_magnitude_is_the_edge_not_the_middle(self):
        def matched(mbps):
            rate = _rate_for(mbps)
            return _evidence(bitrate=1_000_000, own=rate,
                             own_record=_fresh(samples=3, rate=rate))

        self.assertEqual(matched(100).bitrate_state, "declared")
        self.assertEqual(matched(100.001).bitrate_state, BITRATE_CONTRADICTED)


class UnbelievedThroughput(unittest.TestCase):
    def test_a_reading_without_a_record_is_taken_at_face_value(self):
        # A diagnostic or a test double writes the average directly and is asking for it to be
        # used: no age, no spread, no count to judge it by.
        ev = _evidence(own=_rate_for(40), own_record=None)
        self.assertEqual(ev.rate_state, "uninstrumented")
        self.assertEqual(ev.samples, 0)
        self.assertTrue(ev.can_relax)
        self.assertEqual(reserve_window(ev, instability=0.0, workers=4).reason,
                         "fast_stable_link")

    def test_an_empty_record_is_the_same_face_value_claim(self):
        own = _evidence(own=_rate_for(40), own_record=SampleRecord())
        self.assertEqual((own.rate_state, own.can_relax), ("uninstrumented", True))
        prior = _evidence(process=_rate_for(40), process_record=SampleRecord())
        self.assertEqual((prior.rate_state, prior.can_relax), ("inherited", True))

    def test_a_rate_that_arrived_as_text_is_not_a_measurement(self):
        ev = _evidence(own="40000000", process="40000000")
        self.assertEqual(ev.rate_state, "none")
        self.assertFalse(ev.can_relax)
        self.assertEqual(reserve_window(ev, instability=0.0, workers=4).buffer_seconds, 20.0)

    def test_the_process_prior_may_size_a_cold_start_but_says_whose_it_is(self):
        ev = _evidence(process=_rate_for(40), process_record=_fresh())
        self.assertEqual(ev.rate_state, "inherited")
        self.assertTrue(ev.can_relax)
        self.assertEqual(reserve_window(ev, instability=0.0, workers=4).buffer_seconds, 12.0)

    def test_an_average_from_before_the_backend_went_idle_is_not_a_link_speed(self):
        stale_prior = _fresh(age=MAX_RATE_AGE_SECONDS * 4)
        ev = _evidence(process=_rate_for(40), process_record=stale_prior)
        self.assertEqual(ev.rate_state, "none")
        self.assertIsNone(ev.rate_bps)
        self.assertFalse(ev.can_relax)
        window = reserve_window(ev, instability=0.0, workers=4)
        self.assertEqual((window.buffer_seconds, window.reason), (20.0, "balanced"))

    def test_a_stale_own_reading_falls_back_to_a_live_prior(self):
        ev = _evidence(own=_rate_for(40), own_record=_fresh(age=MAX_RATE_AGE_SECONDS * 3),
                       process=_rate_for(3), process_record=_fresh())
        self.assertEqual((ev.rate_state, ev.rate_bps), ("inherited", _rate_for(3)))
        self.assertEqual(ev.headroom(), _rate_for(3) / MEDIAN_BITRATE)
        self.assertEqual(ev.samples, 0)
        self.assertIsNone(ev.rate_age_seconds)

    def test_a_fresh_own_reading_beats_the_prior(self):
        ev = _evidence(own=_rate_for(40), own_record=_fresh(), process=_rate_for(3),
                       process_record=_fresh())
        self.assertEqual((ev.rate_state, ev.rate_bps), ("own", _rate_for(40)))
        self.assertEqual(ev.samples, 3)
        self.assertAlmostEqual(ev.rate_age_seconds, 1.0)

    def test_a_swinging_link_may_keep_depth_but_may_not_buy_speed(self):
        record = _fresh(samples=2, rate=_rate_for(20))
        record.note(_rate_for(0.1), NOW - 1.0)          # the next block barely moved
        ev = _evidence(own=_rate_for(12), own_record=record)   # the mean still says "fast"
        self.assertEqual(ev.rate_state, "own")
        self.assertEqual(ev.samples, 3)
        self.assertFalse(ev.can_relax)
        window = reserve_window(ev, instability=0.0, workers=4)
        self.assertEqual((window.buffer_seconds, window.reason), (20.0, RATE_UNPROVEN))
        self.assertEqual(window.stream_workers, 4)
        # the same swing on a tight link still gets the deeper window: refusing to relax never
        # makes the reserve shallower than the released plan would have been.
        tight = _evidence(bitrate=8_000_000, own=_rate_for(9), own_record=record)
        deep = reserve_window(tight, instability=0.0, workers=4)
        self.assertEqual((deep.buffer_seconds, deep.reason), (36.0, "low_headroom"))


class LadderUnchanged(unittest.TestCase):
    """Believed evidence produces exactly the released plan, threshold for threshold."""

    def test_headroom_boundaries(self):
        cases = [
            (_rate_for(1), 36.0, "low_headroom", 4),
            (_rate_for(3.872), 20.0, "balanced", 4),        # headroom exactly 1.6
            (_rate_for(4), 20.0, "balanced", 4),            # headroom 1.65
            (_rate_for(6.05), 16.0, "stable_link", 2),      # headroom exactly 2.5
            (_rate_for(9), 16.0, "stable_link", 2),         # headroom 3.72
            (_rate_for(10), 12.0, "fast_stable_link", 1),   # headroom 4.13
        ]
        for rate, seconds, reason, workers in cases:
            with self.subTest(rate=rate):
                ev = _evidence(own=rate, own_record=_fresh(rate=rate))
                window = reserve_window(ev, instability=0.0, workers=4)
                self.assertEqual(window.buffer_seconds, seconds)
                self.assertEqual(window.reason, reason)
                self.assertEqual(window.stream_workers, workers)

    def test_instability_overrides_the_evidence_gate(self):
        swings = _fresh(samples=1, rate=_rate_for(40))
        for ev in (_evidence(own=_rate_for(40), own_record=swings),
                   _evidence(bitrate=None), _evidence(bitrate=10 ** 12)):
            with self.subTest(bitrate_state=ev.bitrate_state):
                window = reserve_window(ev, instability=0.8, workers=4)
                self.assertEqual((window.buffer_seconds, window.stream_workers), (40.0, 4))
                self.assertEqual(window.reason, "unstable_link")

    def test_middling_instability_never_buys_the_fastest_window(self):
        # The released gates: fast needs instability < 0.2, stable < 0.4, and neither fires at >= 0.8.
        ev = _evidence(own=_rate_for(10), own_record=_fresh(rate=_rate_for(10)))
        for inst, seconds, reason in ((0.0, 12.0, "fast_stable_link"),
                                      (0.199, 12.0, "fast_stable_link"),
                                      (0.2, 16.0, "stable_link"),
                                      (0.399, 16.0, "stable_link"),
                                      (0.4, 20.0, "balanced"),
                                      (0.79, 20.0, "balanced")):
            with self.subTest(inst=inst):
                window = reserve_window(ev, instability=inst, workers=4)
                self.assertEqual((window.buffer_seconds, window.reason), (seconds, reason))

    def test_no_combination_of_inputs_reaches_a_depth_the_plan_did_not_ship(self):
        rates = (None, 1.0, 500_000.0, _rate_for(3), _rate_for(6.1), _rate_for(4000),
                 float("nan"))
        bitrates = (None, 1_000, MEDIAN_BITRATE, 50_000_000, 10 ** 12)
        records = (None, _fresh(), _fresh(samples=1), _fresh(age=9e5))
        seen = set()
        for own in rates:
            for bitrate in bitrates:
                for record in records:
                    ev = _evidence(bitrate=bitrate, own=own, own_record=record,
                                   process=own, process_record=record)
                    for inst in (0.0, 0.5, 0.9):
                        window = reserve_window(ev, instability=inst, workers=4)
                        seen.add(window.reason)
                        self.assertIn(window.buffer_seconds, SHIPPED_SECONDS)
                        self.assertGreaterEqual(window.stream_workers, 1)
                        self.assertLessEqual(window.stream_workers, 4)
        self.assertTrue(seen)
        # an unbelieved reading is only ever answered with the middle or a deeper window
        for own in rates:
            for bitrate in bitrates:
                for record in records:
                    ev = _evidence(bitrate=bitrate, own=own, own_record=record)
                    if ev.can_relax:
                        continue
                    window = reserve_window(ev, instability=0.0, workers=4)
                    self.assertGreaterEqual(window.buffer_seconds, 20.0)


def _released_plan(bitrate_bps, tp_bps, instability, workers):
    """``ParallelTelegramStreamManager._target_buffer_params`` as shipped at the branch base.

    Copied deliberately: this is a differential snapshot, and the point of it is that the gate does
    not move the ladder for any input it believes.
    """
    if instability >= 0.8:
        return 40.0, workers, "unstable_link"
    eff_bitrate = max(500_000, int(bitrate_bps or 4_000_000))
    if tp_bps is not None and tp_bps > 0:
        headroom = tp_bps / float(eff_bitrate)
        if headroom < 1.6:
            return 36.0, workers, "low_headroom"
        if headroom >= 4.0 and instability < 0.2:
            return 12.0, min(workers, 1), "fast_stable_link"
        if headroom >= 2.5 and instability < 0.4:
            return 16.0, min(workers, 2), "stable_link"
    return 20.0, workers, "balanced"


class ReleasedLadderEquivalence(unittest.TestCase):
    """Believed evidence must reproduce the released plan, and only it, threshold by threshold."""

    BELIEVED_BITRATES = (200_000, 500_000, 1_200_000, 2_400_000, MEDIAN_BITRATE, 4_000_000,
                         6_000_000, 8_000_000, 24_000_000, 50_000_000)
    RATES = (None, 0.0, 1.0, 500_000.0, 1_500_000.0, 2_500_000.0, 3_500_000.0, 6_000_000.0,
             10_000_000.0, 40_000_000.0, 5e9, 1e12)
    INSTABILITIES = (0.0, 0.1, 0.199, 0.2, 0.399, 0.4, 0.79, 0.8, 1.2, 5.0)

    def test_every_believed_input_lands_where_the_released_ladder_put_it(self):
        for bitrate in self.BELIEVED_BITRATES:
            for rate in self.RATES:
                for inst in self.INSTABILITIES:
                    with self.subTest(bitrate=bitrate, rate=rate, inst=inst):
                        # own_record=None is the believed case: the reading carries no history,
                        # so nothing here is judged and the released arithmetic must hold.
                        ev = _evidence(bitrate=bitrate, own=rate, own_record=None)
                        window = reserve_window(ev, instability=inst, workers=4)
                        self.assertEqual(
                            (window.buffer_seconds, window.stream_workers, window.reason),
                            _released_plan(bitrate, rate, inst, 4),
                        )

    def test_a_process_prior_is_equivalent_until_it_goes_stale(self):
        for rate in self.RATES:
            for inst in self.INSTABILITIES:
                with self.subTest(rate=rate, inst=inst):
                    ev = _evidence(own=None, process=rate, process_record=_fresh(age=1.0))
                    window = reserve_window(ev, instability=inst, workers=4)
                    self.assertEqual(
                        (window.buffer_seconds, window.stream_workers, window.reason),
                        _released_plan(MEDIAN_BITRATE, rate, inst, 4),
                    )

    def test_the_gate_changes_the_answer_only_for_the_faults_it_was_written_for(self):
        # Every row is an input the released plan sized from; the second tuple is the new answer.
        swings = _fresh(samples=2, rate=_rate_for(20))
        swings.note(_rate_for(0.1), NOW - 1.0)
        cases = [
            ("bitrate too small to be a film", _evidence(bitrate=1_200, own=_rate_for(80),
                                                         own_record=_fresh()),
             (20.0, "balanced")),
            ("bitrate too large to be a film", _evidence(bitrate=10 ** 12, own=_rate_for(80),
                                                         own_record=_fresh()),
             (20.0, "balanced")),
            ("delivery contradicts the declaration",
             _evidence(bitrate=1_000_000, own=_rate_for(4000), own_record=_fresh(samples=2)),
             (20.0, "balanced")),
            ("link measured before the backend went idle",
             _evidence(own=_rate_for(40), own_record=_fresh(age=MAX_RATE_AGE_SECONDS * 3)),
             (20.0, "balanced")),
            ("last block far from its own mean", _evidence(own=_rate_for(12),
                                                           own_record=swings),
             (20.0, RATE_UNPROVEN)),
        ]
        for label, ev, expected in cases:
            with self.subTest(case=label):
                window = reserve_window(ev, instability=0.0, workers=4)
                self.assertEqual((window.buffer_seconds, window.reason), expected)
                self.assertEqual(window.stream_workers, 4, "a refused claim never cuts workers")

    def test_the_gate_only_replaces_an_answer_with_the_middle_setting(self):
        # Where the gate differs from the released plan it says ``balanced``/``link_unproven`` at the
        # middle depth and keeps the worker cap: it never invents a depth, never goes deeper than the
        # released number for an input it believes, and never takes workers away.
        for bitrate in self.BELIEVED_BITRATES + (None, 1_200, 10 ** 12):
            for rate in self.RATES + (_rate_for(4000),):
                for record in (None, _fresh(), _fresh(samples=2), _fresh(age=9e5)):
                    for inst in self.INSTABILITIES:
                        released, released_workers = _released_plan(bitrate, rate, inst, 4)[:2]
                        with self.subTest(bitrate=bitrate, rate=rate, inst=inst):
                            ev = _evidence(bitrate=bitrate, own=rate, own_record=record)
                            window = reserve_window(ev, instability=inst, workers=4)
                            self.assertIn(window.buffer_seconds, SHIPPED_SECONDS)
                            if window.buffer_seconds != released:
                                self.assertEqual(window.buffer_seconds, 20.0)
                                self.assertFalse(ev.can_relax)
                            self.assertGreaterEqual(window.stream_workers, released_workers)
                            self.assertLessEqual(window.stream_workers, 4)


@unittest.skipUnless(_REPO_PACKAGE, "manager needs the resolver package (CI only)")
class ManagerSignals(unittest.TestCase):
    """The wiring: the transfer path books what the policy then refuses to take on faith."""

    def manager(self, now: float = NOW):
        mgr = ParallelTelegramStreamManager(
            workers=4, global_workers=6, block_size=BLOCK,
            read_ahead_bytes=32 * BLOCK, max_cache_bytes=128 * BLOCK,
        )
        real = ts.time
        ts.time = types.SimpleNamespace(monotonic=lambda: now)
        self.addCleanup(setattr, ts, "time", real)
        clock = ts.time
        return mgr, clock

    def test_a_delivered_block_books_its_own_sample(self):
        mgr, clock = self.manager()
        self.assertIsNone(mgr._key_rate_samples.get("tg:t:a"))
        self.assertEqual(mgr._ewma_record.samples, 0)
        mgr._record_block_rate_locked("tg:t:a", BLOCK, 0.25)
        mgr._record_block_rate_locked("tg:t:a", BLOCK, 0.30)
        record = mgr._key_rate_samples["tg:t:a"]
        self.assertEqual((record.samples, record.last_rate_bps), (2, BLOCK * 8 / 0.30))
        self.assertEqual(mgr._ewma_record.samples, 2)
        self.assertAlmostEqual(record.age_seconds(clock.monotonic()), 0.0)
        plan = mgr.compute_stream_buffer_plan(key="tg:t:a", bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual(plan.reason, "fast_stable_link")
        self.assertEqual((plan.buffer_seconds, plan.stream_workers), (12.0, 1))

    def test_a_junk_sample_is_not_booked(self):
        mgr, _ = self.manager()
        mgr._record_block_rate_locked("tg:t:a", 0, 0.25)
        mgr._record_block_rate_locked("tg:t:a", BLOCK, float("nan"))
        mgr._record_block_rate_locked("tg:t:a", BLOCK, float("inf"))
        self.assertNotIn("tg:t:a", mgr._key_rate_samples)
        self.assertIsNone(mgr._ewma_throughput_bps)
        self.assertIsNone(mgr._key_throughput_bps.get("tg:t:a"))
        plan = mgr.compute_stream_buffer_plan(key="tg:t:a", bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual((plan.buffer_seconds, plan.reason), (20.0, "balanced"))

    def test_the_sample_registry_cannot_grow_past_the_average_it_qualifies(self):
        mgr, _ = self.manager()
        for i in range(200):
            mgr._record_block_rate_locked(f"tg:t:{i}", BLOCK, 0.5)
        self.assertEqual(len(mgr._key_throughput_bps), 128)
        self.assertEqual(set(mgr._key_rate_samples), set(mgr._key_throughput_bps))

    def test_an_implausible_bitrate_gets_the_unknown_item_plan(self):
        for declared, reason in ((10 ** 12, BITRATE_IMPLAUSIBLE), (2_420, BITRATE_IMPLAUSIBLE),
                                 (None, "default")):
            with self.subTest(declared=declared):
                mgr, _ = self.manager()
                mgr._record_block_rate_locked("tg:t:a", BLOCK, 0.05)   # ~84 Mbit/s, fresh
                plan = mgr.compute_stream_buffer_plan(key="tg:t:a", bitrate_bps=declared)
                self.assertEqual(plan.reason, reason)
                self.assertEqual((plan.buffer_seconds, plan.stream_workers), (16.0, 4))
                self.assertEqual(plan.read_ahead_blocks, 32)

    def test_a_contradicted_bitrate_is_answered_as_a_missing_one(self):
        mgr, _ = self.manager()
        mgr._record_block_rate_locked("tg:t:a", BLOCK, 0.001)
        mgr._record_block_rate_locked("tg:t:a", BLOCK, 0.001)
        plan = mgr.compute_stream_buffer_plan(key="tg:t:a", bitrate_bps=1_000_000)
        self.assertEqual(plan.reason, BITRATE_CONTRADICTED)
        self.assertEqual((plan.buffer_seconds, plan.read_ahead_blocks), (16.0, 32))

    def test_the_plan_of_a_new_film_does_not_quote_an_idle_process(self):
        mgr, clock = self.manager()
        mgr._record_block_rate_locked("tg:t:old", BLOCK, 0.05)   # somebody else's film
        clock.monotonic = lambda: NOW + MAX_RATE_AGE_SECONDS * 6
        plan = mgr.compute_stream_buffer_plan(key="tg:t:new", bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual((plan.buffer_seconds, plan.stream_workers), (20.0, 4))
        self.assertEqual(plan.reason, "balanced")

    def test_an_aging_viewers_own_reading_stops_justifying_the_fast_window(self):
        mgr, clock = self.manager()
        key = "tg:t:paused"
        mgr._record_block_rate_locked(key, BLOCK, 0.05)
        mgr._record_block_rate_locked(key, BLOCK, 0.05)
        self.assertEqual(
            mgr.compute_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE).reason,
            "fast_stable_link",
        )
        clock.monotonic = lambda: NOW + MAX_RATE_AGE_SECONDS * 6   # nobody fetched since
        plan = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual((plan.buffer_seconds, plan.reason), (20.0, "balanced"))

    def test_a_swinging_delivery_does_not_claim_a_fast_link(self):
        mgr, _ = self.manager()
        key = "tg:t:swing"
        mgr._record_block_rate_locked(key, BLOCK, BLOCK * 8 / _rate_for(20))   # a burst
        mgr._record_block_rate_locked(key, BLOCK, BLOCK * 8 / _rate_for(0.1))  # then a stall
        plan = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual((plan.buffer_seconds, plan.reason), (20.0, RATE_UNPROVEN))
        self.assertEqual(plan.stream_workers, 4)

    def test_advice_reports_the_state_through_the_reason_it_already_carries(self):
        mgr, _ = self.manager()
        key = "tg:t:advice"
        mgr.note_playback_item(key, 10 ** 12)
        mgr._record_block_rate_locked(key, BLOCK, 0.05)
        advice = mgr.get_adaptive_advice()
        self.assertEqual(advice["reason"], BITRATE_IMPLAUSIBLE)
        self.assertEqual(advice["target_buffer_seconds"], 16.0)
        self.assertEqual(advice["recommended_profile"], "standard")
        # no new payload keys: the vocabulary of the answer is the same document it was
        self.assertNotIn("bitrate_state", advice)
        self.assertNotIn("rate_state", advice)
        self.assertNotIn("evidence", advice)

    def test_a_number_handed_to_the_manager_directly_is_still_believed(self):
        mgr, _ = self.manager()
        key = "tg:t:injected"
        mgr._key_throughput_bps[key] = _rate_for(40)
        plan = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual((plan.buffer_seconds, plan.stream_workers, plan.reason),
                         (12.0, 1, "fast_stable_link"))

    def test_a_bitrate_that_cannot_be_cast_still_gets_an_answer(self):
        mgr, _ = self.manager()
        mgr._record_block_rate_locked("tg:t:a", BLOCK, 0.05)
        for declared, reason in ((float("nan"), "default"), (float("inf"), "default"),
                                 (10 ** 12, BITRATE_IMPLAUSIBLE), (0, "default")):
            with self.subTest(declared=declared):
                plan = mgr.compute_stream_buffer_plan(key="tg:t:a", bitrate_bps=declared)
                self.assertEqual(plan.reason, reason)
                self.assertEqual((plan.buffer_seconds, plan.read_ahead_blocks), (16.0, 32))

    def test_background_and_memory_branches_are_untouched(self):
        mgr, _ = self.manager()
        background = mgr.compute_stream_buffer_plan(key="tg:t:a", bitrate_bps=10 ** 12,
                                                    background=True)
        self.assertEqual((background.buffer_seconds, background.reason), (12.0, "background"))

        class _Pressed:
            settings = types.SimpleNamespace(resume_stable_seconds=15.0)

            def snapshot(self):
                return {"enabled": True, "level": 3, "memory_utilization": 0.95}

        mgr._record_block_rate_locked("tg:t:a", BLOCK, 0.05)
        mgr.resource_governor = _Pressed()
        pressed = mgr.compute_stream_buffer_plan(key="tg:t:a", bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual(pressed.reason, "memory_pressure")
        self.assertLessEqual(pressed.buffer_seconds, 8.0)
        self.assertLessEqual(pressed.stream_workers, 2)
        self.assertLessEqual(pressed.read_ahead_blocks, 4)


if __name__ == "__main__":
    unittest.main()
