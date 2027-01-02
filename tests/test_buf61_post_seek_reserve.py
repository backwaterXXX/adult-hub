"""buf61 P0: the reserve is sized from the position the viewer is actually watching.

``adapt40`` taught the window to doubt a bitrate that cannot describe a film and a rate nobody has
renewed.  Neither of those is what a far seek does to it: after the seek the readings are fresh, the
bitrate is real and the link really was fast -- and every byte behind them was delivered at some
other place in the file.  So the window a reader is handed for a cold region is the one the warm
region earned, which at the top of the ladder means twelve seconds on a single connection, at the
one moment the cushion is empty and the new region is the expensive one.  That is the reported
sequence this file is about: a second of play, a rebuffer, a second of play, a rebuffer -- while
the resolver quotes an average that describes forty minutes elsewhere.

The step lives in :mod:`resolver.buffer_evidence` (a position generation on the sample record, which
gates permission to shrink and supplies the reading to deepen from) and its wiring in
:class:`ParallelTelegramStreamManager` (a demand that leaves the read-ahead window re-anchors it).
This file drives it five ways:

* :class:`PositionSeries` -- what a seek restarts and what it deliberately keeps, including which
  deliveries belong to the generation a seek opened;
* :class:`PostSeekWindow` -- the ladder's answer at an unproven position, at a proven-slow one and
  at a proven-fast one, against the same delivery series with no seek in it;
* :class:`SyntheticLinkRuns` -- before/after playbacks of synthetic link shapes -- a cold region, a
  variable one, an ordinary file nobody seeks -- with the byte envelope pinned;
* :class:`ManagerPositionWiring` -- the cushion a demand has to cross, the plan cut at the open of a
  seeked reader, the shipped ceiling over a run of post-seek samples, the advice profile a seek
  moves, the production defaults the cushion is measured against, and the committed reserve with the
  hysteresis flag opted in for one construction;
* :class:`LiveStreamPositionProvenance` -- the same claims through the transfer path itself, reading
  bytes off a real ``await manager.stream(...)``: a fetch that was still in flight when the viewer
  sought, and a second reader whose deliveries belong to another part of the file -- plus the
  technical head read of an MP4 view, which is bytes about a file rather than a place inside one.

No service, port, database, provider or media is involved: the link is arithmetic, the clocks are
the test's own, and nothing is activated.  Runs in two places.  Under CI, the whole file.  Offline
under ``testguard``, the policy classes only -- that runner stages files flat into a read-only tree
with no project package, so ``resolver.telegram_stream`` is not importable there and the manager
classes are skipped rather than faked:

    .venv/bin/python -B -m unittest tests.test_buf61_post_seek_reserve -v
    ./testguard/testguard.sh tests/test_buf61_post_seek_reserve.py \\
        resolver/buffer_evidence.py tests/test_adapt40_evidence_gate.py
"""
from __future__ import annotations

import asyncio
import os
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "")

try:  # repo layout: the policy as shipped, inside the package
    from resolver.buffer_evidence import (
        LOW_HEADROOM_SECONDS,
        MAX_RATE_AGE_SECONDS,
        MIDDLE_SECONDS,
        MIN_POSITION_SAMPLES_TO_SIZE,
        RATE_INHERITED,
        RATE_OWN,
        RATE_UNPROVEN,
        SampleRecord,
        SourceEvidence,
        assess_source_evidence,
        reserve_window,
        _proven_at_position,
    )

    _REPO_PACKAGE = True
except ImportError:  # testguard: the same file staged flat next to this test
    from buffer_evidence import (
        LOW_HEADROOM_SECONDS,
        MAX_RATE_AGE_SECONDS,
        MIDDLE_SECONDS,
        MIN_POSITION_SAMPLES_TO_SIZE,
        RATE_INHERITED,
        RATE_OWN,
        RATE_UNPROVEN,
        SampleRecord,
        SourceEvidence,
        assess_source_evidence,
        reserve_window,
        _proven_at_position,
    )

    _REPO_PACKAGE = False

if _REPO_PACKAGE:  # E402 is allowed in tests/ and this import must stay conditional
    from resolver.telegram_stream import ParallelTelegramStreamManager

# "Before" for every differential here: the released ladder, imported rather than restated.
try:
    from tests.test_adapt40_evidence_gate import _released_plan
except ImportError:  # testguard stages both files flat under the same names
    from test_adapt40_evidence_gate import _released_plan

#: p50 bitrate of the real 72 h playback population (raport-probe72-recovery-2712 §4).
MEDIAN_BITRATE = 2_420_000
BLOCK = 512 * 1024
NOW = 10_000.0
#: Depths the released plan advertises; a sixth value would be a new policy, not a seek fix.
SHIPPED_SECONDS = (12.0, 16.0, 20.0, 36.0, 40.0)
WORKERS = 4
#: Where the file was watched before the seek, and the region the seek lands on.
WARM_BLOCK = 40
COLD_BLOCK = 4_000


def _rate_for(mbps: float) -> float:
    return mbps * 1_000_000.0


#: A fast, settled warm history: four settled blocks, which is what ``corroborated`` asks for.
WARM_RUN = (_rate_for(40.0),) * 4


def _watched_record(rates, *, start_block=WARM_BLOCK, now=NOW, age=0.4, reanchor=False, window=0):
    """A record the way ``_record_block_rate_locked`` leaves it after real deliveries.

    ``rates`` are per-block delivered bits/s, oldest first, one block each at a consecutive block
    index, so ``block_index`` says where in the file the series was taken.  ``window`` is the cushion
    the reader of that position was handed: with one named, a delivery beyond it is a reading of the
    link and not of the place.
    """
    record = SampleRecord()
    if window:
        record.note_window(start_block, window)
    clock = now - age * max(0, len(rates) - 1)
    for index, rate in enumerate(rates):
        record.note(rate, clock + index * age, start_block + index)
    if reanchor:
        record.reanchor()
    return record


def _ewma(rates, weight=0.4):
    """The per-file average the transfer path keeps beside the record, with the same weights."""
    mean = None
    for rate in rates:
        mean = rate if mean is None else weight * rate + (1.0 - weight) * mean
    return mean


def _seeked(post_rates, *, warm=WARM_RUN, bitrate=MEDIAN_BITRATE, block_seconds=0.4, now=NOW):
    """Believed warm evidence, a seek, then the deliveries that landed after it.

    Returns ``(evidence, record, mean)`` for the *after* arm, built from the same series the
    :func:`_unseeked` arm sees so the two differ only by the position generation.
    """
    rates = tuple(warm) + tuple(post_rates)
    mean = _ewma(rates)
    stamp = now + block_seconds * len(post_rates)
    record = _watched_record(warm, now=stamp, age=block_seconds, reanchor=True)
    for index, rate in enumerate(post_rates):
        record.note(rate, stamp, COLD_BLOCK + index)
    ev = assess_source_evidence(
        declared_bitrate_bps=bitrate, own_rate_bps=mean, own_record=record,
        process_rate_bps=_ewma(warm), process_record=None, now=stamp,
    )
    return ev, record, mean


def _unseeked(post_rates, *, warm=WARM_RUN, bitrate=MEDIAN_BITRATE, block_seconds=0.4, now=NOW):
    """The same deliveries with no seek between them: what the released code answers from."""
    rates = tuple(warm) + tuple(post_rates)
    stamp = now + block_seconds * len(post_rates)
    return assess_source_evidence(
        declared_bitrate_bps=bitrate, own_rate_bps=_ewma(rates),
        own_record=_watched_record(rates, now=stamp, age=block_seconds),
        process_rate_bps=_ewma(warm), process_record=None, now=stamp,
    )


def _answer(evidence):
    """(seconds, workers, reason) at settled stability, which is what the seek changes."""
    window = reserve_window(evidence, instability=0.0, workers=WORKERS)
    return (window.buffer_seconds, window.stream_workers, window.reason)


class PositionSeries(unittest.TestCase):
    """What a seek restarts, and what it deliberately does not throw away."""

    def test_a_run_without_a_seek_has_one_position_and_no_second_series(self):
        record = _watched_record(WARM_RUN)
        self.assertEqual(record.epoch, 0)
        self.assertEqual((record.position_samples, record.position_rate_bps), (0, None))
        self.assertTrue(record.proven_at_position, "the history is the position it measured")
        self.assertEqual(record.block_index, WARM_BLOCK + len(WARM_RUN) - 1)

    def test_reanchoring_keeps_the_link_history_and_restarts_the_position_reading(self):
        record = _watched_record(WARM_RUN)
        kept = (record.samples, record.last_rate_bps, record.last_seen, record.block_index)
        self.assertEqual(record.reanchor(), 1)
        self.assertEqual((record.samples, record.last_rate_bps, record.last_seen), kept[:3],
                         "the readings that describe the link survive the position")
        self.assertEqual(record.block_index, kept[3], "re-anchoring is not a delivery")
        self.assertEqual((record.position_samples, record.position_rate_bps), (0, None))
        self.assertFalse(record.proven_at_position, "nothing has landed at the new place yet")

    def test_the_first_delivery_at_the_new_position_seeds_the_position_reading(self):
        record = _watched_record(WARM_RUN)
        record.reanchor()
        record.note(_rate_for(3.0), NOW + 1.0, COLD_BLOCK)
        self.assertEqual((record.position_samples, record.position_rate_bps), (1, _rate_for(3.0)))
        self.assertEqual(record.samples, len(WARM_RUN) + 1, "the link count keeps the old blocks")
        self.assertEqual(record.block_index, COLD_BLOCK)
        self.assertFalse(record.proven_at_position, "one block at a new place is not a reading yet")
        record.note(_rate_for(5.0), NOW + 2.0, COLD_BLOCK + 1)
        self.assertTrue(record.proven_at_position)
        self.assertAlmostEqual(record.position_rate_bps, _rate_for(3.8), places=2)

    def test_the_position_reading_is_seeded_by_the_new_region_not_drags_the_old_average(self):
        record = _watched_record(WARM_RUN)
        record.reanchor()
        for index in range(6):
            record.note(_rate_for(3.0), NOW + index, COLD_BLOCK + index)
        self.assertEqual(record.position_samples, 6)
        self.assertAlmostEqual(record.position_rate_bps, _rate_for(3.0), places=2)
        self.assertGreater(_ewma(WARM_RUN + (_rate_for(3.0),) * 6), record.position_rate_bps,
                           "the per-file average still carries the warm position: that is the bug")

    def test_a_rate_that_is_not_a_rate_does_not_prove_the_position(self):
        record = _watched_record(WARM_RUN)
        record.reanchor()
        for junk in ("fast", float("nan"), 0, -1, None, True):
            record.note(junk, NOW, COLD_BLOCK)
        self.assertEqual((record.position_samples, record.position_rate_bps), (0, None))
        self.assertFalse(record.proven_at_position, "a rejected delivery is not evidence of a link")

    def test_each_seek_starts_another_generation(self):
        record = _watched_record(WARM_RUN)
        self.assertEqual((record.reanchor(), record.reanchor(), record.epoch), (1, 2, 2))
        record.note(_rate_for(9.0), NOW, COLD_BLOCK)
        self.assertEqual(record.position_samples, 1)
        record.reanchor()
        self.assertEqual((record.position_samples, record.position_rate_bps), (0, None))

    def test_a_delivery_outside_the_cushion_is_a_link_reading_only(self):
        # The heart of the provenance fix: bytes from the place the viewer left are a real reading of
        # the link and a false reading of the position, so they raise ``samples`` and nothing else.
        record = _watched_record(WARM_RUN)
        record.reanchor(COLD_BLOCK, 8)
        self.assertEqual((record.block_index, record.window_blocks), (COLD_BLOCK, 8))
        record.note(_rate_for(40.0), NOW + 1.0, WARM_BLOCK)
        self.assertEqual(record.samples, len(WARM_RUN) + 1, "the block really was delivered")
        self.assertEqual(record.last_rate_bps, _rate_for(40.0))
        self.assertEqual(record.block_index, COLD_BLOCK, "and it really did not land here")
        self.assertEqual((record.position_samples, record.position_rate_bps), (0, None))
        self.assertFalse(record.proven_at_position)

    def test_a_run_of_stragglers_never_walks_the_anchor_back(self):
        # Without this the cascade AGY named is automatic: each stale block drags the anchor towards
        # the region being left, so the next demand of the new region is "another seek" forever.
        record = _watched_record(WARM_RUN)
        record.reanchor(COLD_BLOCK, 8)
        for index in range(6):
            record.note(_rate_for(40.0), NOW + index, WARM_BLOCK - index)
        self.assertEqual(record.block_index, COLD_BLOCK)
        self.assertEqual(record.position_samples, 0)
        self.assertEqual(record.samples, len(WARM_RUN) + 6)

    def test_the_anchor_marches_with_the_reader_and_stops_at_the_cushion(self):
        record = _watched_record(WARM_RUN)
        record.reanchor(COLD_BLOCK, 4)
        for index in range(4):
            record.note(_rate_for(3.0), NOW + index, COLD_BLOCK + index)
        self.assertEqual(record.block_index, COLD_BLOCK + 3)
        self.assertEqual(record.position_samples, 4)
        record.note(_rate_for(3.0), NOW + 9, COLD_BLOCK + 20)
        self.assertEqual((record.block_index, record.position_samples), (COLD_BLOCK + 3, 4))

    def test_a_named_anchor_reaches_at_least_the_block_that_was_asked_for(self):
        record = _watched_record(WARM_RUN)
        record.reanchor(COLD_BLOCK, 0)
        self.assertEqual(record.window_blocks, 1, "the demanded block is inside its own cushion")
        record.note(_rate_for(3.0), NOW, COLD_BLOCK)
        self.assertEqual(record.position_samples, 1)
        record.note(_rate_for(3.0), NOW + 1, COLD_BLOCK + 5)
        self.assertEqual(record.position_samples, 1, "a cushion nobody named does not stretch")

    def test_an_unnamed_anchor_leaves_the_reach_to_the_next_plan(self):
        # ``reanchor()`` with no block is the policy-level shape: a generation whose cushion the
        # caller has not named yet measures whatever lands, exactly as before position tracking.
        record = _watched_record(WARM_RUN)
        record.reanchor()
        self.assertEqual(record.window_blocks, 0)
        record.note(_rate_for(3.0), NOW, COLD_BLOCK)
        self.assertEqual((record.block_index, record.position_samples), (COLD_BLOCK, 1))

    def test_a_cushion_of_no_blocks_is_not_a_cushion(self):
        record = SampleRecord()
        record.note_window(10, 0)
        self.assertEqual((record.block_index, record.window_blocks), (None, 0))
        record.note_window(10, -3)
        self.assertEqual((record.block_index, record.window_blocks), (None, 0))


class PostSeekWindow(unittest.TestCase):
    """The ladder, asked about a position its readings were not taken at."""

    def test_pre_seek_evidence_alone_does_not_buy_the_shallowest_window(self):
        fast = _unseeked(WARM_RUN)
        self.assertTrue(fast.can_relax)
        self.assertEqual(
            _answer(fast), (12.0, 1, "fast_stable_link"),
            "the released answer, which is the trap this file exists for",
        )
        seeked, record, _mean = _seeked(())
        self.assertEqual(record.position_samples, 0, "the position has been left, not measured")
        self.assertFalse(record.proven_at_position)
        self.assertFalse(seeked.can_relax)
        self.assertEqual(_answer(seeked)[:2], (MIDDLE_SECONDS, WORKERS),
                         "a held window must keep its fill rate, or the hold is pointless")
        self.assertEqual(_answer(seeked)[2], RATE_UNPROVEN)

    def test_the_position_reading_deepens_the_window_within_two_cold_blocks(self):
        ev, record, mean = _seeked((_rate_for(0.9),) * 2)
        self.assertEqual(ev.rate_state, "own")
        self.assertEqual(record.position_samples, MIN_POSITION_SAMPLES_TO_SIZE)
        self.assertAlmostEqual(ev.position_rate_bps, _rate_for(0.9), places=2)
        self.assertEqual(ev.rate_bps, mean, "the link estimate is untouched by the seek")
        self.assertGreater(ev.rate_bps, 10.0 * ev.position_rate_bps,
                           "the average still describes the warm region; the reading does not")
        self.assertEqual(_answer(ev), (LOW_HEADROOM_SECONDS, WORKERS, "low_headroom"))

    def test_a_single_cold_block_neither_shrinks_the_reserve_nor_deepens_it(self):
        # The first block at a new position pays for a fresh connection and the cold region around
        # it, so it is not yet a reading: it must not buy the shallow window (that is the gate) and
        # must not spend the deep one either (that is the corroboration bound).
        ev, record, _mean = _seeked((_rate_for(20.0),))
        self.assertEqual(record.position_samples, 1)
        self.assertFalse(record.proven_at_position)
        self.assertFalse(ev.can_relax)
        self.assertIsNone(ev.position_rate_bps)
        self.assertEqual(_answer(ev), (MIDDLE_SECONDS, WORKERS, RATE_UNPROVEN))
        settled, _r, _m = _seeked((_rate_for(20.0),) * 2)
        self.assertEqual(_answer(settled)[0], 12.0, "a proven-fast region is not charged for")

    def test_the_shallowest_window_returns_on_a_proven_fast_new_position(self):
        # Nothing here taxes a good link for the length of a film: two settled blocks at the new
        # place are enough to hand the shallow window back, so the change costs no bytes beyond the
        # first refresh.
        ev, _record, _mean = _seeked((_rate_for(40.0),) * 2)
        self.assertTrue(ev.can_relax)
        self.assertAlmostEqual(ev.position_rate_bps, _rate_for(40.0), places=2)
        self.assertEqual(_answer(ev), (12.0, 1, "fast_stable_link"))

    def test_a_seek_only_ever_moves_the_answer_deeper_or_leaves_it(self):
        # The invariant the whole change rests on, against the same delivery series with no seek in
        # it: the position generation may withhold a shrink and it may add a deeper reading, it may
        # never find a shallower window than the ladder already had.
        posts = (
            (_rate_for(0.05),) * 4, (_rate_for(0.9),) * 2, (_rate_for(20.0),),
            (_rate_for(40.0),) * 3,
            (_rate_for(0.9), _rate_for(14.0), _rate_for(0.7), _rate_for(9.0)),
            (_rate_for(4000.0),) * 3, (_rate_for(2.4), _rate_for(2.4)),
        )
        for post in posts:
            for bitrate in (None, MEDIAN_BITRATE, 5_450_000):
                with self.subTest(post=post[0], bitrate=bitrate):
                    old = _answer(_unseeked(post, bitrate=bitrate))
                    new, _record, _mean = _seeked(post, bitrate=bitrate)
                    new = _answer(new)
                    self.assertIn(new[0], SHIPPED_SECONDS)
                    self.assertGreaterEqual(new[0], old[0],
                                            f"a seek bought a shallower window: {old} -> {new}")
                    self.assertLessEqual(new[1], WORKERS)

    def test_an_unanchored_record_is_answered_exactly_as_the_released_ladder_answered_it(self):
        # Without a position change the new path is not entered at all, so every believed input
        # still lands where adapt40 pinned it.
        # Settled series only: a run whose last block disagrees with its own mean is the swinging
        # case adapt40 reviewed, not an input this change is allowed to answer differently.
        believed = (
            (MEDIAN_BITRATE, (_rate_for(40.0),) * 8),
            (MEDIAN_BITRATE, (_rate_for(40.0),) * 4 + (_rate_for(36.0), _rate_for(44.0))),
            (MEDIAN_BITRATE, (_rate_for(5.0),) * 6),
            (5_450_000, (_rate_for(3.0),) * 6),
            (5_450_000, (_rate_for(10.0),) * 4 + (_rate_for(11.0), _rate_for(9.0))),
            (5_450_000, (_rate_for(16.0),) * 4 + (_rate_for(15.0), _rate_for(17.0))),
            (200_000, (_rate_for(40.0),) * 6),
            (100_000_000, (_rate_for(60.0),) * 4 + (_rate_for(55.0), _rate_for(65.0))),
        )
        for bitrate, rates in believed:
            with self.subTest(bitrate=bitrate, first=rates[0], last=rates[-1]):
                ev = _unseeked(rates[4:], bitrate=bitrate, warm=rates[:4])
                self.assertEqual(ev.rate_state, "own")
                self.assertTrue(ev.can_relax, "this row is meant to be believed")
                self.assertIsNone(ev.position_rate_bps, "no seek, no second reading")
                self.assertEqual(_answer(ev), _released_plan(bitrate, _ewma(rates), 0.0, WORKERS))

    def test_a_rejected_bitrate_keeps_the_verdict_adapt40_gave_it(self):
        # buf61 may not turn a position correction into a depth of its own for inputs adapt40
        # already refuses to size from.
        for bitrate in (None, 1_200, 10 ** 12):
            with self.subTest(bitrate=bitrate):
                before = _unseeked((_rate_for(0.9),) * 2, bitrate=bitrate)
                after, _record, _mean = _seeked((_rate_for(0.9),) * 2, bitrate=bitrate)
                self.assertEqual(after.bitrate_state, before.bitrate_state)
                self.assertEqual(after.bitrate_bps, before.bitrate_bps)
                self.assertEqual(_answer(after), _answer(before))

    def test_an_inherited_prior_is_still_judged_as_a_prior(self):
        # A stale own reading falls back to the process average, which has no position to be wrong
        # about -- adapt40 reviewed that answer and the seek gate leaves it alone *when nobody sought*.
        record = _watched_record(WARM_RUN, now=NOW - 1e6)
        ev = assess_source_evidence(
            declared_bitrate_bps=MEDIAN_BITRATE, own_rate_bps=_ewma(WARM_RUN),
            own_record=record, process_rate_bps=_rate_for(40.0), now=NOW,
        )
        self.assertEqual(ev.rate_state, "inherited")
        self.assertTrue(ev.can_relax, "a prior is a statement about the box, not this position")
        self.assertIsNone(ev.position_rate_bps)
        self.assertEqual(_answer(ev), (12.0, 1, "fast_stable_link"))

    def test_falling_back_to_the_prior_does_not_undo_the_seek(self):
        # The gap AGY found: ``rate_state`` says which number sized the window, ``can_relax`` has to
        # answer whether that number was measured here -- and the two questions are independent.  A
        # pause longer than the reading's age inherits the box average and leaves the viewer exactly
        # where they sought to.
        record = _watched_record(WARM_RUN, now=NOW - 1e6, reanchor=True)
        ev = assess_source_evidence(
            declared_bitrate_bps=MEDIAN_BITRATE, own_rate_bps=_ewma(WARM_RUN),
            own_record=record, process_rate_bps=_rate_for(40.0), now=NOW,
        )
        self.assertEqual(ev.rate_state, "inherited", "the *number* is still the process prior")
        self.assertFalse(ev.can_relax, "the *claim* is still about the position nobody has read")
        self.assertIsNone(ev.position_rate_bps, "an inherited reading gets no invented position")
        self.assertEqual(_answer(ev), (MIDDLE_SECONDS, WORKERS, RATE_UNPROVEN))

    def test_a_record_that_booked_nothing_speaks_for_the_process_and_not_for_a_place(self):
        # The boundary of the rule above, named rather than assumed: the refusal is a claim about
        # *booked* deliveries.  An empty record has none -- not even a position to have left -- which
        # is the uninstrumented case adapt40 chose to believe, and ``note_position_change`` cannot
        # re-anchor a record with no delivery on the books (pinned in ManagerPositionWiring).
        empty = SampleRecord()
        empty.reanchor()
        self.assertEqual(empty.samples, 0)
        ev = assess_source_evidence(
            declared_bitrate_bps=MEDIAN_BITRATE, own_rate_bps=_rate_for(40.0),
            own_record=empty, process_rate_bps=None, now=NOW,
        )
        self.assertEqual((ev.rate_state, ev.can_relax), ("uninstrumented", True))

    def test_a_cushion_holds_the_gate_shut_over_a_run_of_stale_deliveries(self):
        # Four blocks arriving from the region being left are four link readings and no position
        # evidence at all: the shrink stays refused until bytes land where the reader was handed.
        rates = (_rate_for(40.0),) * 4
        record = _watched_record(rates, now=NOW - 0.4, reanchor=True, window=0)
        record.reanchor(COLD_BLOCK, 6)
        for index, rate in enumerate(rates):
            record.note(rate, NOW, WARM_BLOCK + index)
        self.assertEqual((record.samples, record.position_samples), (len(rates) * 2, 0))
        ev = assess_source_evidence(
            declared_bitrate_bps=MEDIAN_BITRATE, own_rate_bps=_ewma(rates), own_record=record,
            process_rate_bps=None, now=NOW,
        )
        self.assertEqual(ev.rate_state, "own")
        self.assertFalse(ev.can_relax)
        self.assertEqual(_answer(ev), (MIDDLE_SECONDS, WORKERS, RATE_UNPROVEN))
        for index in range(MIN_POSITION_SAMPLES_TO_SIZE):
            record.note(_rate_for(40.0), NOW, COLD_BLOCK + index)
        self.assertTrue(record.proven_at_position, "two blocks of their own are enough")
        ev = assess_source_evidence(
            declared_bitrate_bps=MEDIAN_BITRATE, own_rate_bps=_ewma(rates), own_record=record,
            process_rate_bps=None, now=NOW,
        )
        self.assertTrue(ev.can_relax)
        self.assertEqual(_answer(ev)[:2], (12.0, 1))

    def test_an_uninstrumented_reading_is_still_taken_at_face_value(self):
        ev = assess_source_evidence(
            declared_bitrate_bps=MEDIAN_BITRATE, own_rate_bps=_rate_for(40.0),
            own_record=SampleRecord(), process_rate_bps=None, now=NOW,
        )
        self.assertEqual((ev.rate_state, ev.can_relax), ("uninstrumented", True))
        self.assertEqual(_answer(ev), (12.0, 1, "fast_stable_link"))

    def test_evidence_without_a_position_reading_has_the_released_headroom(self):
        plain = SourceEvidence(bitrate_bps=MEDIAN_BITRATE, bitrate_state="declared",
                              rate_bps=_rate_for(10.0), rate_state="own", samples=3,
                              rate_age_seconds=0.5, can_relax=True)
        self.assertAlmostEqual(plain.headroom(), _rate_for(10.0) / MEDIAN_BITRATE, places=6)
        slower = SourceEvidence(bitrate_bps=MEDIAN_BITRATE, bitrate_state="declared",
                              rate_bps=_rate_for(10.0), rate_state="own", samples=3,
                              rate_age_seconds=0.5, can_relax=True,
                              position_rate_bps=_rate_for(0.9))
        self.assertAlmostEqual(slower.headroom(), _rate_for(0.9) / MEDIAN_BITRATE, places=6)
        faster = SourceEvidence(bitrate_bps=MEDIAN_BITRATE, bitrate_state="declared",
                              rate_bps=_rate_for(0.9), rate_state="own", samples=3,
                              rate_age_seconds=0.5, can_relax=True,
                              position_rate_bps=_rate_for(30.0))
        self.assertAlmostEqual(faster.headroom(), _rate_for(0.9) / MEDIAN_BITRATE, places=6,
                              msg="the position reading is only ever the pessimistic side")


class _Link:
    """One synthetic link shape: what a connection delivers where the viewer now is.

    Deliberately coarse and not a claim about a CDN.  A connection opened to a position nothing was
    fetched from pays for the handshake and the cold region around it before it sustains anything,
    which is exactly the effect an average taken at the old position cannot see.
    """

    def __init__(self, *, per_connection_bps, setup_seconds=0.05, connection_seconds=None):
        self.per_connection_bps = float(per_connection_bps)
        self.setup_seconds = float(setup_seconds)
        #: A brand-new connection's first byte: setup, handshake and slow start.
        self.connection_seconds = (4.0 * self.setup_seconds
                                   if connection_seconds is None else float(connection_seconds))

    def block_seconds(self, block_bytes, rate=None):
        return self.setup_seconds + (block_bytes * 8.0) / float(rate or self.per_connection_bps)


def _window_blocks(seconds, bitrate, block_bytes, ceiling):
    """The manager's own byte arithmetic: seconds of media, in whole blocks, inside the ceiling."""
    return max(1, min(ceiling, int((bitrate / 8.0) * seconds + block_bytes - 1) // block_bytes))


def _playback(policy, link, *, rates=None, seek=True, bitrate=MEDIAN_BITRATE, block_bytes=BLOCK,
              ceiling=32, blocks=48, refresh_every=4):
    """One synthetic playback of a region, with the reserve chosen by ``policy``.

    ``"released"`` reproduces today's behaviour (the shipped ladder over the per-file average);
    ``"seek"`` runs the real policy over a record re-anchored at the seek, i.e. this change.
    ``seek=False`` leaves the record on the position it measured, which is an ordinary file nobody
    seeks in and the case where the two arms must agree byte for byte.

    A block may only be requested once the reader has consumed the block ``read_ahead_blocks``
    behind it, so the reserve -- not only the connection count -- decides how much cushion exists;
    ``stream_workers`` connections deliver, each paying the link once per block; the reader takes a
    block every ``block_bytes*8/bitrate`` seconds and waits whenever none has landed.

    A delivery is booked at the link's own rate, without the handshake and slow-start charge
    ``_store_fetched_block_locked`` would measure into it, so the position series here is optimistic:
    the depth this model keeps back is a lower bound on the correction, not a claim about a trip.
    """
    record = _watched_record(WARM_RUN, reanchor=(seek and policy == "seek"))
    mean = _ewma(WARM_RUN)
    block_media = (block_bytes * 8.0) / bitrate
    pool = [link.connection_seconds] * WORKERS
    play_end: list = []
    depths: list = []
    stall_indices: list = []
    starved = 0.0
    requested = 0
    peak_resident = 0
    first_block = 0.0
    for index in range(blocks):
        if index % refresh_every == 0:
            if policy == "released":
                seconds, workers, reason = _released_plan(bitrate, mean, 0.0, WORKERS)
            else:
                evidence = assess_source_evidence(
                    declared_bitrate_bps=bitrate, own_rate_bps=mean, own_record=record,
                    process_rate_bps=mean, process_record=None, now=NOW + index * block_media,
                )
                window = reserve_window(evidence, instability=0.0, workers=WORKERS)
                seconds, workers, reason = (
                    window.buffer_seconds, window.stream_workers, window.reason)
            depths.append((seconds, workers, reason))
        depth = _window_blocks(seconds, bitrate, block_bytes, ceiling)
        if seek and policy == "seek":
            # The manager names the cushion at every refresh of a marching reader
            # (``_note_position_window(key, cur_blk, plan.read_ahead_blocks)``), so the model does
            # the same: the reader sits on its current block, and the envelope claim below is about
            # the bytes it holds *there*, not about a fixed address it left blocks ago.
            record.note_window(COLD_BLOCK + index, depth)
        # The reader holds no more than ``depth`` blocks, so a request waits for the block that
        # many places back to be consumed.
        allowed = 0.0 if index < depth else play_end[index - depth]
        slot = min(range(workers), key=lambda i: pool[i])
        rate = link.per_connection_bps if not rates else rates[index % len(rates)]
        arrival = max(allowed, pool[slot]) + link.block_seconds(block_bytes, rate)
        pool[slot] = arrival
        requested += 1
        first_block = first_block or arrival
        need = play_end[index - 1] if index else 0.0
        if arrival > need:
            if index:
                stall_indices.append(index)
                starved += arrival - need
            play_end.append(arrival + block_media)
        else:
            play_end.append(need + block_media)
        played = sum(1 for end in play_end if end <= arrival)
        peak_resident = max(peak_resident, index + 1 - played)
        mean = rate if mean is None else 0.4 * rate + 0.6 * mean
        record.note(rate, NOW + index * block_media, COLD_BLOCK + index)
    return {
        "depths": depths,
        "stalls": len(stall_indices),
        "stall_indices": stall_indices,
        "starved": round(starved, 3),
        "first_block": round(first_block, 3),
        "requested_blocks": requested,
        "peak_resident": peak_resident,
        "wall": round(play_end[-1], 3) if play_end else 0.0,
    }


def _flips(depths):
    """How often the committed depth moved: the churn the activation criteria watch."""
    return sum(1 for a, b in zip(depths, depths[1:]) if a[0] != b[0])


class SyntheticLinkRuns(unittest.TestCase):
    """Before and after, on the link shapes the pilot reports as the post-seek failure."""

    def test_a_cold_region_no_longer_gets_the_window_the_warm_one_earned(self):
        cold = _Link(per_connection_bps=_rate_for(0.9), setup_seconds=0.8, connection_seconds=6.4)
        before = _playback("released", cold)
        after = _playback("seek", cold)
        self.assertGreaterEqual(before["stalls"], 3,
                                f"the released run did not starve, so it proves nothing: {before}")
        self.assertEqual(after["stalls"], 0, f"post-seek stalls survive the change: {after}")
        self.assertLess(after["starved"], before["starved"])
        self.assertLess(after["wall"], before["wall"],
                        "the same media took longer to deliver once the reserve adapted")
        self.assertEqual(after["first_block"], before["first_block"],
                         "a deeper reserve must not delay the first frame")

    def test_the_released_run_starves_in_the_reported_pattern(self):
        # Pin the symptom, not just the cure: the released arm opens on twelve seconds over a single
        # connection and then plays one block per stall, which is "1 s grania, rebuffer".
        cold = _Link(per_connection_bps=_rate_for(0.9), setup_seconds=0.8, connection_seconds=6.4)
        before = _playback("released", cold, blocks=16)
        self.assertEqual(before["depths"][0], (12.0, 1, "fast_stable_link"))
        self.assertEqual(before["stall_indices"], [1, 2, 3], before)
        after = _playback("seek", cold, blocks=16)
        self.assertEqual(after["depths"][0], (MIDDLE_SECONDS, WORKERS, RATE_UNPROVEN))
        self.assertEqual(after["stall_indices"], [], after)
        self.assertEqual(after["requested_blocks"], before["requested_blocks"],
                         "the fix spent bytes on blocks nobody asked for")

    def test_a_variable_region_holds_the_fill_rate_instead_of_collapsing(self):
        # The region the viewer lands on swings by an order of magnitude between blocks. The old
        # average still says "fast and stable", so the released arm hands out one connection, and a
        # single connection cannot cover a swing; the position series keeps four busy until the
        # region proves itself.
        variable = _Link(per_connection_bps=_rate_for(3.0), setup_seconds=0.8,
                         connection_seconds=6.4)
        swings = (_rate_for(0.9), _rate_for(14.0), _rate_for(0.7), _rate_for(9.0))
        before = _playback("released", variable, rates=swings, blocks=32)
        after = _playback("seek", variable, rates=swings, blocks=32)
        self.assertGreaterEqual(before["stalls"], 3, before)
        self.assertLess(after["stalls"], before["stalls"], f"{before} -> {after}")
        self.assertEqual(after["first_block"], before["first_block"])
        self.assertLessEqual(_flips(after["depths"]), _flips(before["depths"]) + 1,
                             f"the committed depth started oscillating: {after['depths']}")
        for depths in (before["depths"], after["depths"]):
            for seconds, _workers, _reason in depths:
                self.assertIn(seconds, SHIPPED_SECONDS)

    def test_an_ordinary_file_nobody_seeks_is_answered_exactly_as_it_was(self):
        warm = _Link(per_connection_bps=_rate_for(40.0), setup_seconds=0.05)
        before = _playback("released", warm, seek=False, blocks=32)
        after = _playback("seek", warm, seek=False, blocks=32)
        self.assertEqual(after["depths"], before["depths"],
                         "a good link pays for the position gate in depth it does not need")
        self.assertEqual(after["requested_blocks"], before["requested_blocks"])
        self.assertEqual(after["stalls"], before["stalls"])
        self.assertEqual(after["wall"], before["wall"])

    def test_a_fast_new_position_gets_its_shallow_window_back_at_the_next_refresh(self):
        # The direction the hysteresis already encodes, on the synthetic link: a seek into a region
        # that turns out to be cheap is released as soon as two blocks prove it, so the correction
        # is not a permanent tax on bytes and memory.
        fast = _Link(per_connection_bps=_rate_for(60.0), setup_seconds=0.1, connection_seconds=0.4)
        after = _playback("seek", fast, blocks=32)
        self.assertEqual(after["depths"][0], (MIDDLE_SECONDS, WORKERS, RATE_UNPROVEN))
        self.assertEqual(after["depths"][1][:2], (12.0, 1))
        self.assertEqual(after["stalls"], 0, after)
        self.assertLess(after["peak_resident"],
                        _window_blocks(MIDDLE_SECONDS, MEDIAN_BITRATE, BLOCK, 32))

    def test_the_reserve_never_reaches_past_the_shipped_read_ahead_ceiling(self):
        shapes = (
            _Link(per_connection_bps=_rate_for(0.9), setup_seconds=0.8, connection_seconds=6.4),
            _Link(per_connection_bps=_rate_for(0.05), setup_seconds=2.0, connection_seconds=8.0),
            _Link(per_connection_bps=_rate_for(400.0), setup_seconds=0.01),
        )
        for policy in ("released", "seek"):
            for link in shapes:
                with self.subTest(policy=policy, cap=link.per_connection_bps):
                    run = _playback(policy, link, ceiling=16, blocks=24)
                    self.assertLessEqual(run["peak_resident"], 16,
                                         "the reserve held more bytes than the configured window")
                    # The model requests exactly the media it plays, so a request count is a tautology
                    # and was dropped: the envelope claim is the peak it had to *hold*, against the
                    # widest window the policy was allowed to name.  A sixth, deeper rung would break
                    # the second assertion while leaving every count the old one checked unchanged.
                    deepest = max(_window_blocks(seconds, MEDIAN_BITRATE, BLOCK, 16)
                                  for seconds, _workers, _reason in run["depths"])
                    self.assertLessEqual(run["peak_resident"], deepest,
                                         f"bytes held past the widest handed window: {run}")
                    for seconds, _workers, _reason in run["depths"]:
                        self.assertLessEqual(seconds, max(SHIPPED_SECONDS))
                        self.assertLessEqual(
                            _window_blocks(seconds, MEDIAN_BITRATE, BLOCK, 16), 16)
                    if link.per_connection_bps < MEDIAN_BITRATE:
                        self.assertEqual(deepest, 16, "the slow shapes never reached the clamp itself")

    def test_a_link_slower_than_the_bitrate_is_not_pretended_away(self):
        # Honest limit: no reserve plays a 2.42 Mbps film over 0.15 Mbps. The position series
        # changes how quickly the run reaches the deepest shipped window, not whether it needs one.
        hopeless = _Link(per_connection_bps=_rate_for(0.15), setup_seconds=0.5,
                         connection_seconds=2.0)
        before = _playback("released", hopeless, blocks=24)
        after = _playback("seek", hopeless, blocks=24)
        self.assertGreater(before["stalls"], 0)
        self.assertGreater(after["stalls"], 0)
        self.assertGreaterEqual(after["stall_indices"][0], before["stall_indices"][0])
        self.assertEqual(after["depths"][0][0], MIDDLE_SECONDS)
        self.assertEqual(after["depths"][-1][0], LOW_HEADROOM_SECONDS)
        self.assertLessEqual(after["starved"], before["starved"])


@unittest.skipUnless(_REPO_PACKAGE, "manager needs the resolver package (CI only)")
class ManagerPositionWiring(unittest.TestCase):
    """The transfer path names the position; the policy does the arithmetic."""

    def manager(self):
        return ParallelTelegramStreamManager(
            workers=WORKERS, global_workers=6, block_size=BLOCK,
            read_ahead_bytes=16 * BLOCK, max_cache_bytes=128 * BLOCK,
        )

    def armed(self, mgr, key="tg:t:a"):
        """Warm, settled, believed evidence for ``key``, taken around block ``WARM_BLOCK``.

        Stamped on the manager's own clock: :meth:`_source_evidence` reads ``time.monotonic()``, so
        a fixture clock here would only be testing the age gate.
        """
        mgr._key_throughput_bps[key] = _ewma(WARM_RUN)
        mgr._key_rate_samples[key] = _watched_record(WARM_RUN, now=time.monotonic())
        return key

    def test_a_demand_inside_the_read_ahead_window_is_not_a_seek(self):
        mgr = self.manager()
        horizon = mgr.read_ahead_bytes // mgr.block_size
        last = WARM_BLOCK + len(WARM_RUN) - 1
        for offset in (0, 1, horizon - 1, -(horizon - 1)):
            with self.subTest(offset=offset):
                key = self.armed(mgr)
                self.assertFalse(mgr.note_position_change(key, last + offset))
                self.assertEqual(mgr._key_rate_samples[key].epoch, 0)

    def test_a_demand_beyond_the_read_ahead_window_starts_a_new_generation(self):
        mgr = self.manager()
        horizon = mgr.read_ahead_bytes // mgr.block_size
        last = WARM_BLOCK + len(WARM_RUN) - 1
        key = self.armed(mgr)
        target = last + horizon + 1
        self.assertTrue(mgr.note_position_change(key, target))
        record = mgr._key_rate_samples[key]
        self.assertEqual((record.epoch, record.position_samples), (1, 0))
        self.assertEqual((record.block_index, record.window_blocks), (target, horizon),
                         "the new generation is anchored where the reader asked to be, not where the"
                         " last byte happened to land")
        self.assertEqual(record.samples, len(WARM_RUN), "re-anchoring is not a delivery")
        self.assertEqual(record.last_rate_bps, _ewma(WARM_RUN), "and it forgets nothing")
        self.assertTrue(mgr.note_position_change(key, target - horizon - 1),
                        "a step back out of the cushion is the same seek")
        self.assertEqual((record.epoch, record.block_index), (2, target - horizon - 1))
        self.assertFalse(mgr.note_position_change(key, record.block_index + horizon),
                         "inside the horizon again is inside the cushion again")

    def test_the_cushion_is_the_window_the_reader_holds_not_the_addressable_span(self):
        # AGY's second finding, at the shipped numbers: 32 MiB of read-ahead is 64 blocks of 512 KiB
        # while a proven-fast link is handed seven, so a seek of a few seconds of media cleared none
        # of the old horizon and the reader kept the window the region it left had earned.
        mgr = ParallelTelegramStreamManager(workers=3, global_workers=6)
        capacity = mgr.read_ahead_bytes // mgr.block_size
        key = self.armed(mgr, "tg:t:production")
        plan = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, WARM_BLOCK)
        record = mgr._key_rate_samples[key]
        self.assertEqual(record.epoch, 0, "the warm reader opened where its evidence was taken")
        self.assertLess(plan.read_ahead_blocks, capacity,
                        f"{plan.read_ahead_blocks} blocks of cushion against {capacity} addressable")
        self.assertEqual(record.window_blocks, plan.read_ahead_blocks)
        inside = WARM_BLOCK + plan.read_ahead_blocks
        self.assertFalse(mgr.note_position_change(key, inside),
                         "the last block of the cushion the reader holds is still this position")
        self.assertTrue(mgr.note_position_change(key, inside + 1),
                        "one block past it is a seek, seconds of media away")

    def test_a_prewarm_only_series_holds_the_configured_read_ahead_as_its_horizon(self):
        """hy-buf65 P2 (second half), pinned as a decision rather than tightened inside an RC.

        ``window_blocks`` is written by a *viewer* plan (:meth:`_note_position_window`).  A file that
        has only ever been prewarmed in the background therefore has no cushion on record, and
        :meth:`note_position_change` falls back to the configured read-ahead -- 64 blocks of 512 KiB at
        the constructor default, 128 at ``DEFAULT_TELEGRAM_READ_AHEAD_BYTES``.  The first viewer of such
        a file who opens inside that span is not recognised as having left the prewarm, so it is sized
        from the prewarm's readings: the near-seek keeps the answer v0.8.42 gave, which is the one shape
        this step does not correct.

        Tightening the fallback was weighed and refused for this release.  Any threshold below the
        read-ahead also turns an ordinary resume into a seek, discarding a position series a
        reconnecting client had just earned and holding its window deep -- a second, unmeasured policy
        change smuggled into the release whose ON window is meant to measure the first.  The error here
        is under-correction only: the prewarm's region really was read over this link, so the window is
        sized from a real reading, never from a place the record cannot reach.  The case therefore
        asserts the number and its two-sided consequence: change the fallback and this fails, with the
        reason written down.
        """
        mgr = ParallelTelegramStreamManager(workers=3, global_workers=6)
        capacity = mgr.read_ahead_bytes // mgr.block_size
        key = self.armed(mgr, "tg:t:prewarm-horizon")
        record = mgr._key_rate_samples[key]
        self.assertEqual(record.window_blocks, 0, "a background prewarm records no cushion")

        last = record.block_index                 # the prewarm's last delivery, not its first demand
        near = last + capacity - 1                # the last block the fallback still calls "no seek"
        plan = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, near)
        self.assertEqual(record.epoch, 0, "the demand was not recognised as leaving the prewarm")
        self.assertTrue(_proven_at_position(record, near),
                        "so the plan is cut from the prewarm's own readings, which is the gap")
        self.assertNotEqual(plan.reason, RATE_UNPROVEN,
                            "and the answer it gets is the shallow one the warm region earned")
        self.assertGreaterEqual(record.window_blocks, 1,
                                "the viewer that was served this way now has a cushion on record")
        after = WARM_BLOCK + record.window_blocks + 1
        self.assertTrue(mgr.note_position_change(key, after),
                        "from here on the near-seek is measured against that cushion, not the ceiling")

        mgr2 = ParallelTelegramStreamManager(workers=3, global_workers=6)
        key2 = self.armed(mgr2, "tg:t:prewarm-beyond")
        far = last + capacity + 1
        self.assertTrue(mgr2.note_position_change(key2, far),
                        "one block past the read-ahead the same demand is a seek")
        held = mgr2._viewer_stream_buffer_plan(key2, MEDIAN_BITRATE, False, {}, far)
        self.assertEqual(held.reason, RATE_UNPROVEN, "and the cold region is refused the warm answer")

    def test_a_late_sample_from_the_place_being_left_holds_the_window_deeper_never_shallower(self):
        """hy-buf65 P2 (first half): real, safe-sided, and on released code -- so pinned, not changed.

        :meth:`SampleRecord.note` books *every* delivery into the link estimate, ``last_rate_bps``
        included, whatever region it was fetched for: the number is a property of the connection, and a
        block that finished its trip after a seek did use that connection.  :func:`_swinging` reads that
        field, so one straggler from the place being left -- a delivery 20x off the believed rate --
        suppresses ``can_relax`` at the position the viewer actually occupies, and the window stays a
        step deeper than its own readings had earned.

        That is an error in the direction the ladder is allowed to be wrong in: it can never under-buffer
        a viewer, which is the failure this whole line of work exists to remove.  The proposed
        alternative (compare the last *position* sample with ``position_rate_bps``) would also silence
        the swing detector for the samples it was written for, on a file two readers pull at once, and
        ``_swinging`` is join40/adapt40 policy already shipped -- not PR #57's.  Pinning the shape here
        is what an RC branch can honestly do with it: the day the comparison changes, the direction of
        the change has to be argued against this case.
        """
        mgr = self.manager()
        key = self.armed(mgr)
        held = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, COLD_BLOCK)
        record = mgr._key_rate_samples[key]
        fast_s = (BLOCK * 8.0) / _rate_for(60.0)
        for index in range(held.read_ahead_blocks):
            mgr._record_block_rate_locked(key, BLOCK, fast_s, COLD_BLOCK + index)
        self.assertTrue(record.proven_at_position, "the cold region has its own readings now")
        settled = mgr._source_evidence(key, MEDIAN_BITRATE, COLD_BLOCK)
        self.assertTrue(settled.can_relax, "and the ladder is willing to shrink for them")
        shallow = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE,
                                                   position_block=COLD_BLOCK)
        self.assertLess(shallow.read_ahead_blocks, held.read_ahead_blocks,
                        "the readings had earned a smaller window before anything interfered")

        straggler_s = (BLOCK * 8.0) / _rate_for(2.0)      # a crawl, from the region being left
        mgr._record_block_rate_locked(key, BLOCK, straggler_s, WARM_BLOCK)
        self.assertEqual(record.position_samples, held.read_ahead_blocks,
                         "an out-of-position delivery books no reading of this position")
        self.assertAlmostEqual(record.last_rate_bps, _rate_for(2.0),
                               msg="and yet it is the number the swing detector looks at")
        disturbed = mgr._source_evidence(key, MEDIAN_BITRATE, COLD_BLOCK)
        self.assertFalse(disturbed.can_relax, "so the earned shrink is refused by a sample from "
                                              "somewhere else in the file")
        deeper = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE,
                                                  position_block=COLD_BLOCK)
        self.assertGreaterEqual(deeper.read_ahead_blocks, shallow.read_ahead_blocks,
                                "and the refusal only ever costs cushion, never a rebuffer")

    def test_a_straggler_from_the_position_being_left_cannot_prove_the_new_one(self):
        # The transfer path books every delivered block, so the only thing standing between an
        # in-flight fetch and a false "this region is measured" claim is the cushion on the record.
        mgr = self.manager()
        key = self.armed(mgr)
        mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, COLD_BLOCK)
        record = mgr._key_rate_samples[key]
        self.assertEqual((record.epoch, record.block_index), (1, COLD_BLOCK))
        for index in range(4):
            mgr._record_block_rate_locked(key, BLOCK, 0.5, WARM_BLOCK + index)
        self.assertEqual(record.block_index, COLD_BLOCK, "the old place did not re-claim the anchor")
        self.assertEqual(record.position_samples, 0, "and it funded no reading of the new one")
        ev = mgr._source_evidence(key, MEDIAN_BITRATE)
        self.assertEqual(ev.rate_state, RATE_OWN)
        self.assertFalse(ev.can_relax)
        self.assertEqual(mgr.committed_stream_buffer_plan(
            key=key, bitrate_bps=MEDIAN_BITRATE).reason, RATE_UNPROVEN)

    def test_a_reader_marching_inside_its_cushion_is_not_declared_a_seeker_every_block(self):
        # Without a demand-side anchor each reconnect re-anchored the generation it had just started,
        # so a viewer stepping along a timeline never accumulated two samples and the held window
        # became permanent.  One seek, then no more.
        mgr = self.manager()
        key = self.armed(mgr)
        epochs = []
        position = COLD_BLOCK
        for _ in range(6):
            plan = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, position)
            epochs.append(mgr._key_rate_samples[key].epoch)
            self.assertGreaterEqual(plan.read_ahead_blocks, 2)
            position += 1
        self.assertEqual(epochs, [1] * 6, f"the same walk declared itself a seek {epochs}")

    def test_the_cushion_follows_a_shrinking_plan_instead_of_stranding_the_reader(self):
        mgr = self.manager()
        key = self.armed(mgr)
        held = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, COLD_BLOCK)
        record = mgr._key_rate_samples[key]
        self.assertEqual(record.window_blocks, held.read_ahead_blocks)
        fast_s = (BLOCK * 8.0) / _rate_for(60.0)
        for index in range(held.read_ahead_blocks):
            mgr._record_block_rate_locked(key, BLOCK, fast_s, COLD_BLOCK + index)
        self.assertTrue(record.proven_at_position)
        shallow = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {},
                                                 COLD_BLOCK + held.read_ahead_blocks)
        self.assertLess(shallow.read_ahead_blocks, held.read_ahead_blocks,
                        "the proven-fast region was not released")
        self.assertEqual(record.window_blocks, shallow.read_ahead_blocks)
        self.assertEqual(record.epoch, 1, "the reader that stayed inside its cushion is still here")
        self.assertFalse(mgr.note_position_change(key, record.block_index + shallow.read_ahead_blocks))

    def test_a_seek_followed_by_a_long_pause_still_refuses_the_shrink(self):
        # The gap AGY found at the manager: the *number* may age out and fall back to the process
        # prior, the position does not become measured because nobody fetched for a while.
        mgr = self.manager()
        key = self.armed(mgr)
        mgr._ewma_throughput_bps = _rate_for(40.0)
        mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, COLD_BLOCK)
        record = mgr._key_rate_samples[key]
        record.last_seen = time.monotonic() - (2 * 120.0)
        ev = mgr._source_evidence(key, MEDIAN_BITRATE)
        self.assertEqual(ev.rate_state, RATE_INHERITED, "the reading aged out, as adapt40 designed")
        self.assertFalse(ev.can_relax, "and the position it aged out of is still unmeasured")
        plan = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual((plan.buffer_seconds, plan.reason), (MIDDLE_SECONDS, RATE_UNPROVEN))
        warm = _watched_record(WARM_RUN)   # the same film with no seek in it
        self.assertTrue(warm.proven_at_position)

    def test_two_viewers_of_one_film_in_two_regions_are_charged_in_depth_not_in_truth(self):
        # The shared per-film record is an inherited limit, stated here instead of argued away: two
        # readers a thousand blocks apart do re-anchor each other.  What they may never do is buy a
        # shallower window from bytes the other one watched, which is the failure this file exists for.
        mgr = self.manager()
        key = self.armed(mgr)
        first = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, WARM_BLOCK)
        self.assertEqual(first.reason, "fast_stable_link", "the warm reader is believed")
        reasons = []
        for position in (COLD_BLOCK, WARM_BLOCK, COLD_BLOCK, WARM_BLOCK):
            reasons.append(mgr._viewer_stream_buffer_plan(
                key, MEDIAN_BITRATE, False, {}, position).reason)
        self.assertEqual(reasons, [RATE_UNPROVEN] * 4,
                         f"a position nobody delivered to bought a window: {reasons}")
        self.assertGreaterEqual(mgr._key_rate_samples[key].epoch, 4)
        self.assertEqual(mgr._key_rate_samples[key].position_samples, 0)

    def test_a_film_nobody_has_delivered_has_no_position_to_leave(self):
        mgr = self.manager()
        self.assertFalse(mgr.note_position_change("tg:t:never-fetched", 900))
        self.assertFalse(mgr.note_position_change("", 900))
        mgr._key_rate_samples["tg:t:b"] = SampleRecord()
        self.assertFalse(mgr.note_position_change("tg:t:b", 900), "no block, no position")

    def test_the_plan_cut_at_a_seeked_open_holds_the_middle_depth(self):
        mgr = self.manager()
        key = self.armed(mgr)
        released = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual((released.buffer_seconds, released.stream_workers, released.reason),
                         (12.0, 1, "fast_stable_link"),
                         "before: the warm position's answer, twelve seconds on one connection")
        plan = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, COLD_BLOCK)
        self.assertEqual((plan.buffer_seconds, plan.reason), (MIDDLE_SECONDS, RATE_UNPROVEN))
        self.assertEqual(plan.stream_workers, WORKERS)
        ceiling = mgr.read_ahead_bytes // mgr.block_size
        self.assertLessEqual(plan.read_ahead_blocks, ceiling)
        self.assertGreater(plan.read_ahead_blocks, released.read_ahead_blocks,
                           "the seeked open was handed fewer blocks than the warm one")

    def test_a_background_pull_does_not_move_the_viewer_to_a_new_position(self):
        mgr = self.manager()
        key = self.armed(mgr)
        plan = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, True, {}, COLD_BLOCK)
        self.assertEqual(mgr._key_rate_samples[key].epoch, 0, "a prewarm is not the viewer seeking")
        self.assertNotIn(key, mgr._key_bitrate_bps, "background sizing stays untouched")
        self.assertEqual((plan.buffer_seconds, plan.reason), (12.0, "background"))

    def test_a_demand_at_the_position_already_being_read_is_not_a_seek(self):
        mgr = self.manager()
        key = self.armed(mgr)
        horizon = mgr.read_ahead_bytes // mgr.block_size
        mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {}, WARM_BLOCK + horizon)
        self.assertEqual(mgr._key_rate_samples[key].epoch, 0,
                         "a reconnect one window on must not throw the earned reserve away")

    def test_post_seek_deliveries_move_the_plan_onto_the_measured_rate(self):
        mgr = self.manager()
        key = self.armed(mgr)
        mgr.note_position_change(key, COLD_BLOCK)
        slow_s = (BLOCK * 8.0) / _rate_for(0.9)
        for index in range(4):
            mgr._record_block_rate_locked(key, BLOCK, slow_s, COLD_BLOCK + index)
        ceiling = mgr.read_ahead_bytes // mgr.block_size
        plan = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual((plan.buffer_seconds, plan.reason), (LOW_HEADROOM_SECONDS, "low_headroom"))
        self.assertEqual(plan.read_ahead_blocks, ceiling,
                         "the deep window is still clamped to the shipped read-ahead")
        self.assertEqual(plan.stream_workers, WORKERS)
        fast_s = (BLOCK * 8.0) / _rate_for(60.0)
        for index in range(4, 14):
            mgr._record_block_rate_locked(key, BLOCK, fast_s, COLD_BLOCK + index)
        back = mgr.compute_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual((back.buffer_seconds, back.reason), (12.0, "fast_stable_link"),
                         "a proven-fast region gets its bytes back, and holds them no longer")
        self.assertLess(back.read_ahead_blocks, plan.read_ahead_blocks)

    def test_the_advice_profile_follows_the_position_instead_of_the_last_position(self):
        mgr = self.manager()
        key = self.armed(mgr)
        mgr._viewing_streams[key] = 1
        mgr._session_items["sess-buf61"] = key
        # The advice answers for the film the transfer path recorded, so that is what has to be
        # on the books -- the caller cannot name one.
        mgr.note_playback_item(key, MEDIAN_BITRATE)
        first = mgr.get_adaptive_advice(playback_session_id="sess-buf61")
        self.assertEqual(first["recommended_profile"], "fast_start")
        self.assertTrue(mgr.note_position_change(key, COLD_BLOCK))
        advice = mgr.get_adaptive_advice(playback_session_id="sess-buf61")
        self.assertNotEqual(advice["recommended_profile"], "fast_start",
                            "the client is still told to buffer three seconds at a cold region")
        self.assertEqual(advice["target_buffer_seconds"], MIDDLE_SECONDS)
        self.assertEqual(advice["parallel_downloads"], WORKERS)
        # The payload shape itself is pinned exhaustively by test_buffer825_activation; the key the
        # seek moves is the one already there, so no new field is needed to say it.
        self.assertEqual(advice["reason"], RATE_UNPROVEN)

    def test_a_record_evicted_with_its_average_cannot_inherit_another_films_position(self):
        mgr = self.manager()
        for index in range(200):
            mgr._record_block_rate_locked(f"tg:t:{index}", BLOCK, 0.5, index)
        self.assertEqual(len(mgr._key_throughput_bps), 128)
        self.assertEqual(set(mgr._key_rate_samples), set(mgr._key_throughput_bps))
        self.assertTrue(all(record.epoch == 0 for record in mgr._key_rate_samples.values()))
        self.assertTrue(all(record.block_index is not None
                            for record in mgr._key_rate_samples.values()))

    def test_the_hysteresis_flag_default_is_untouched_by_the_position_gate(self):
        mgr = self.manager()
        self.assertFalse(mgr._reserve.enabled)
        key = self.armed(mgr)
        mgr.note_position_change(key, COLD_BLOCK)
        held = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual(held.reason, RATE_UNPROVEN)
        self.assertNotIn("+held", held.reason)
        self.assertEqual(mgr._reserve.diagnostics(key)["enabled"], False)

    def test_an_enabled_hysteresis_holds_the_seek_window_without_moving_the_gate(self):
        """The interaction AGY §6 named, measured instead of assumed.

        Nothing here turns the flag on for production -- the shipped default stays off, asserted a
        test earlier -- this arm opts in for one construction, so that "a deeper post-seek window is
        frozen for the retire dwell" is a known bound rather than an untested risk.
        """
        with patch.dict(os.environ, {"PLAYBACK_BUFFER_HYSTERESIS_ENABLED": "true"}):
            mgr = self.manager()
        self.assertTrue(mgr._reserve.enabled, "shipped default is off; this arm asks for it")
        key = self.armed(mgr)
        self.assertTrue(mgr.note_position_change(key, COLD_BLOCK))
        held = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE,
                                                position_block=COLD_BLOCK)
        self.assertEqual((held.buffer_seconds, held.stream_workers, held.reason),
                         (MIDDLE_SECONDS, WORKERS, RATE_UNPROVEN))
        # Two blocks of the reader's own and the position is believed again, so the *desired*
        # answer is the shallow one: what still holds the depth is the dwell, not the gate.
        mgr._key_rate_samples[key] = _watched_record(
            WARM_RUN, start_block=COLD_BLOCK, now=time.monotonic(), window=32)
        relaxed = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE,
                                                   position_block=COLD_BLOCK)
        self.assertEqual(relaxed.desired_reason, "fast_stable_link",
                         "the gate opened as soon as the position was measured where the reader sits")
        self.assertEqual(relaxed.reason, "fast_stable_link+held")
        self.assertEqual((relaxed.buffer_seconds, relaxed.stream_workers), (MIDDLE_SECONDS, WORKERS),
                         "the retreat waits out retire_dwell_seconds, which is the documented cost")



#: Live-manager scale.  A 64 KiB block whose gate the case holds is measured by the manager against
#: its own 5 ms floor (``_record_block_rate_locked``), so a delivery this test drives with loop turns
#: alone books the same rate every time: no timer is involved, and no assertion here rests on how
#: fast a runner happened to be.  The rate that comes out (~105 Mbps) is far above the 2.42 Mbps
#: item and far below the 100x contradiction gate, which is what makes the shallow answer available
#: to test at all.
LIVE_BLOCK = 64 * 1024
LIVE_TOTAL_BLOCKS = 4_200
LIVE_TOTAL = LIVE_BLOCK * LIVE_TOTAL_BLOCKS
LIVE_COLD_BLOCK = 4_000
LIVE_WARM_BLOCKS = 8
LIVE_HEAD_BLOCKS = 3
_LIVE_SETTLE = 400


def _live_bytes(offset: int, length: int) -> bytes:
    return bytes(((offset + i) * 7 + 3) % 256 for i in range(length))


class _GatedProvider:
    """Fake Telegram whose fetches the case stops mid-air.

    Every block starts answered; ``hold`` closes a gate, so a held block is a fetch that began and
    has not finished.  That is the only way to make bytes land *after* a seek made while they were on
    their way, instead of after a wall-clock interval the case guessed at.
    """

    def __init__(self) -> None:
        self.held: dict = {}
        self.parked: dict = {}
        self.requested: list = []
        self.landed: list = []

    def hold(self, blocks) -> list:
        gates = []
        for blk in blocks:
            gate = asyncio.Event()
            self.held[int(blk)] = gate
            gates.append(gate)
        return gates

    def release(self, gates) -> None:
        for gate in gates:
            gate.set()

    def release_all(self) -> None:
        for gate in self.held.values():
            gate.set()

    async def __call__(self, offset: int, length: int) -> bytes:
        blk = offset // LIVE_BLOCK
        self.requested.append(blk)
        gate = self.held.get(blk)
        if gate is not None:
            self.parked.setdefault(blk, gate)
            await gate.wait()
        self.landed.append(blk)
        return _live_bytes(offset, length)


@unittest.skipUnless(_REPO_PACKAGE, "the transfer path needs the resolver package (CI only)")
class LiveStreamPositionProvenance(unittest.IsolatedAsyncioTestCase):
    """The provenance rules on bytes that came off a real ``await manager.stream(...)``.

    The classes above hand a record a delivery list; this one makes the manager fetch, holds a fetch
    in mid-air and seeks the viewer over it, then reads the plan back out of the manager's own state
    -- the race AGY named (§1, §3) without a timing guess in it.  Nothing here opens a socket, a
    port, a database or a file: the link is a coroutine returning bytes and every turn of it belongs
    to the case.
    """

    async def _settle(self, rounds: int = _LIVE_SETTLE) -> None:
        """Let every ready callback run; no wall-clock timer is involved."""
        for _ in range(rounds):
            await asyncio.sleep(0)

    async def _read(self, gen, blocks: int) -> list:
        out = []
        for _ in range(blocks):
            out.append(await asyncio.wait_for(gen.__anext__(), timeout=20.0))
        return out

    async def _started(self, provider, block: int) -> None:
        """Wait until a worker of the manager is actually fetching ``block``.

        That is the precondition being tested -- in flight, not merely queued -- and it is bounded:
        a demand the scheduler never picked up fails the case instead of hanging the suite.
        """
        for _ in range(50):
            await self._settle(20)
            if block in provider.requested:
                return
        self.fail(f"the manager never started fetching block {block}")

    def manager(self) -> ParallelTelegramStreamManager:
        return ParallelTelegramStreamManager(
            workers=WORKERS, global_workers=6, block_size=LIVE_BLOCK,
            read_ahead_bytes=32 * LIVE_BLOCK, max_cache_bytes=256 * LIVE_BLOCK,
            cache_ttl_seconds=300, download_timeout_seconds=10.0, timeout_retries=0,
            error_retries=0, block_resume_budget_seconds=10.0,
            demand_wait_deadline_seconds=30.0,
        )

    async def test_bytes_landing_after_a_seek_are_link_evidence_and_not_a_new_position(self):
        """The in-flight case: a fetch that began at the old place lands after the viewer left it."""
        mgr, provider = self.manager(), _GatedProvider()
        self.addAsyncCleanup(mgr.close)
        self.addCleanup(provider.release_all)
        key = "tg:t:in-flight"
        cold_blocks = provider.hold(range(LIVE_COLD_BLOCK, LIVE_COLD_BLOCK + 4))
        stragglers = provider.hold(range(4, LIVE_WARM_BLOCKS))   # 4,5,6,7: on their way, not landed

        warm = mgr.stream(key, 0, LIVE_BLOCK * LIVE_WARM_BLOCKS, LIVE_TOTAL, provider,
                          account_id="acct-63", bitrate_bps=MEDIAN_BITRATE, background=True)
        self.assertEqual(len(await self._read(warm, 4)), 4)      # blocks 0..3 are the warm history
        await self._started(provider, 4)
        record = mgr._key_rate_samples[key]
        self.assertEqual((record.epoch, record.samples), (0, 4))
        self.assertTrue(record.proven_at_position, "the warm region is believed, as it should be")

        viewer = mgr.stream(key, LIVE_COLD_BLOCK * LIVE_BLOCK, LIVE_BLOCK * 4, LIVE_TOTAL,
                            provider, account_id="acct-63", bitrate_bps=MEDIAN_BITRATE)
        pending = asyncio.ensure_future(viewer.__anext__())
        self.addCleanup(pending.cancel)
        await self._settle()
        self.assertEqual(record.epoch, 1, "the viewer is standing where nothing has been delivered")
        self.assertEqual(record.block_index, LIVE_COLD_BLOCK,
                         "the generation is anchored at the block that was asked for")
        self.assertEqual(record.position_samples, 0)

        provider.release(stragglers)          # the in-flight bytes land *after* the seek
        self.assertEqual(len(await self._read(warm, LIVE_WARM_BLOCKS - 4)), LIVE_WARM_BLOCKS - 4)
        self.assertEqual(record.block_index, LIVE_COLD_BLOCK,
                         "a delivery from the region being left does not re-claim the position")
        self.assertEqual(record.position_samples, 0,
                         "and it funds no reading of the place the viewer asked for")
        self.assertEqual(record.samples, LIVE_WARM_BLOCKS,
                         "but it is still booked: it is a reading of the link")
        evidence = mgr._source_evidence(key, MEDIAN_BITRATE, LIVE_COLD_BLOCK)
        self.assertEqual(evidence.rate_state, RATE_OWN)
        self.assertFalse(evidence.can_relax)
        held = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE,
                                                position_block=LIVE_COLD_BLOCK)
        self.assertEqual((held.buffer_seconds, held.reason), (MIDDLE_SECONDS, RATE_UNPROVEN))
        self.assertEqual(held.stream_workers, mgr.workers, "a held window keeps its fill rate")

        record.last_seen -= MAX_RATE_AGE_SECONDS + 1.0
        paused = mgr._source_evidence(key, MEDIAN_BITRATE, LIVE_COLD_BLOCK)
        self.assertEqual(paused.rate_state, RATE_INHERITED,
                         "the pause is the fallback adapt40 already ships")
        self.assertFalse(paused.can_relax,
                         "and an old number from elsewhere does not un-seek the viewer")
        record.last_seen += MAX_RATE_AGE_SECONDS + 1.0

        provider.release(cold_blocks)                          # the viewer's own region lands
        await pending
        self.assertEqual(len(await self._read(viewer, 3)), 3)
        self.assertEqual(record.position_samples, 4, "one generation, four samples, no more")
        self.assertTrue(record.reaches(LIVE_COLD_BLOCK + 3))
        self.assertFalse(record.reaches(LIVE_WARM_BLOCKS - 1),
                         "and the region they left is outside the series this one just became")
        await viewer.aclose()
        await warm.aclose()

    async def test_a_second_reader_of_one_cannot_lend_its_position_to_the_first(self):
        """The MP4-view shape: bytes of the head, demanded while a viewer sits at a cold region."""
        mgr, provider = self.manager(), _GatedProvider()
        self.addAsyncCleanup(mgr.close)
        self.addCleanup(provider.release_all)
        key = "tg:t:mp4-view-shaped"
        cold_blocks = provider.hold(range(LIVE_COLD_BLOCK, LIVE_COLD_BLOCK + 2))
        head_blocks = provider.hold(range(LIVE_HEAD_BLOCKS))   # the head is uncached: those bytes
        # really move, and the gate is what lets the case open them at the moment they should land.

        # What the film looked like before either reader: a settled pull of some other region.
        warm = mgr.stream(key, WARM_BLOCK * LIVE_BLOCK,
                          LIVE_BLOCK * LIVE_HEAD_BLOCKS, LIVE_TOTAL, provider,
                          account_id="acct-63", bitrate_bps=MEDIAN_BITRATE, background=True)
        self.assertEqual(len(await self._read(warm, LIVE_HEAD_BLOCKS)), LIVE_HEAD_BLOCKS)
        record = mgr._key_rate_samples[key]
        self.assertEqual(record.samples, LIVE_HEAD_BLOCKS)

        viewer = mgr.stream(key, LIVE_COLD_BLOCK * LIVE_BLOCK, LIVE_BLOCK * 2, LIVE_TOTAL,
                            provider, account_id="acct-63", bitrate_bps=MEDIAN_BITRATE)
        pending = asyncio.ensure_future(viewer.__anext__())
        self.addCleanup(pending.cancel)
        await self._settle()
        self.assertEqual((record.epoch, record.block_index, record.position_samples),
                         (1, LIVE_COLD_BLOCK, 0))
        await self._started(provider, LIVE_COLD_BLOCK)

        # ``_read_head_block`` streams the stored key with only ``playback_session_id`` stripped, so
        # these three fetches are booked against the film the viewer is watching.
        head = mgr.stream(key, 0, LIVE_BLOCK * LIVE_HEAD_BLOCKS, LIVE_TOTAL, provider,
                          account_id="acct-63", bitrate_bps=MEDIAN_BITRATE)
        provider.release(head_blocks)   # the head is what the case is measuring, not a dead gate
        self.assertEqual(len(await self._read(head, LIVE_HEAD_BLOCKS)), LIVE_HEAD_BLOCKS)
        self.assertEqual(record.samples, LIVE_HEAD_BLOCKS * 2, "the head bytes were real deliveries")
        self.assertEqual((record.position_block_start, record.position_block_last), (0, 2))
        self.assertTrue(record.proven_at_position,
                        "by count alone the film now looks measured -- which is the leak")
        self.assertFalse(record.reaches(LIVE_COLD_BLOCK),
                         "and the viewer is nowhere the head was measured")
        self.assertTrue(record.reaches(1), "the series does belong to the head")

        lent = mgr.committed_stream_buffer_plan(key=key, bitrate_bps=MEDIAN_BITRATE,
                                                position_block=LIVE_COLD_BLOCK)
        self.assertEqual((lent.buffer_seconds, lent.reason), (MIDDLE_SECONDS, RATE_UNPROVEN),
                         "another reader's head bytes bought this viewer a shallower window")
        self.assertNotEqual(mgr.committed_stream_buffer_plan(
            key=key, bitrate_bps=MEDIAN_BITRATE, position_block=1).reason, RATE_UNPROVEN,
            "the reader that measured the head is still believed at the head: the rule is not a tax")

        reopened = mgr._viewer_stream_buffer_plan(key, MEDIAN_BITRATE, False, {},
                                                  LIVE_COLD_BLOCK + 1)
        self.assertEqual((reopened.reason, reopened.buffer_seconds),
                         (RATE_UNPROVEN, MIDDLE_SECONDS), "a demand of the viewer's own restarts it")
        self.assertEqual(record.position_samples, 0, "the head series was not carried across")

        provider.release(cold_blocks)                        # the viewer's own region finally lands
        await pending
        self.assertEqual(len(await self._read(viewer, 1)), 1)
        self.assertEqual(record.position_samples, 2,
                         "two bytes of the viewer's own are a position again at once")
        self.assertTrue(record.reaches(LIVE_COLD_BLOCK + 1))
        self.assertFalse(record.reaches(1), "and the head region is not part of this series either")
        await head.aclose()
        await viewer.aclose()
        await warm.aclose()

    async def test_a_marching_viewer_does_not_stretch_the_series_a_head_read_began(self):
        """A reader that walks past a foreign generation has to end it, not relocate it.

        ``stream`` re-cuts its plan every fourth block and names the block it is drinking from, and
        that refresh is the one demand in the life of a reader which never passed through
        :meth:`ParallelTelegramStreamManager._viewer_stream_buffer_plan` -- so it was the one demand
        nothing checked for a seek.  ``_note_position_window`` only moves the anchor, so it walked
        ``block_index`` from the head read's ``1`` to ``4005`` and kept the series those two bytes
        opened: :meth:`SampleRecord.at_position` judges a delivery against the anchor, so the cold
        blocks landing there were booked into the head's reading, and
        :func:`buffer_evidence._proven_at_position` then answered "measured" for the middle of a film
        nobody had fetched.  ``position_block_start..position_block_last`` went ``[0, 1]`` ->
        ``[0, 4005]`` across four thousand blocks of nothing.

        The case above could not see it: it hands the record to ``_viewer_stream_buffer_plan``, which
        does re-anchor.  This one drives the real loop.
        """
        mgr, provider = self.manager(), _GatedProvider()
        self.addAsyncCleanup(mgr.close)
        self.addCleanup(provider.release_all)
        key = "tg:t:refresh-stretch"
        # Two cold blocks held mid-air: the reader's next demand, already on its way, landing after a
        # head read of the same film reopened the series somewhere four thousand blocks away.
        stragglers = provider.hold([LIVE_COLD_BLOCK + 4, LIVE_COLD_BLOCK + 5])

        viewer = mgr.stream(key, LIVE_COLD_BLOCK * LIVE_BLOCK, LIVE_BLOCK * 12, LIVE_TOTAL,
                            provider, account_id="acct-63", bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual(len(await self._read(viewer, 4)), 4)
        record = mgr._key_rate_samples[key]
        self.assertEqual((record.epoch, record.block_index), (0, LIVE_COLD_BLOCK + 3),
                         "the viewer is the only thing that has touched this film")

        head_blocks = provider.hold(range(LIVE_HEAD_BLOCKS))
        head = mgr.stream(key, 0, LIVE_BLOCK * LIVE_HEAD_BLOCKS, LIVE_TOTAL, provider,
                          account_id="acct-63", bitrate_bps=MEDIAN_BITRATE)
        pending = asyncio.ensure_future(head.__anext__())
        await self._settle()
        await self._started(provider, 0)
        provider.release(head_blocks)
        self.assertEqual(len(await asyncio.wait_for(pending, 20.0)), LIVE_BLOCK,
                         "stream yields one block at a time, and this one was the head's")
        self.assertEqual(len(await self._read(head, LIVE_HEAD_BLOCKS - 1)), LIVE_HEAD_BLOCKS - 1)
        self.assertEqual(record.epoch, 1, "the head read opened a generation of its own")
        self.assertEqual((record.position_block_start, record.position_block_last),
                         (0, LIVE_HEAD_BLOCKS - 1))
        self.assertFalse(record.reaches(LIVE_COLD_BLOCK),
                         "two bytes of header are not evidence at the cold region")

        provider.release(stragglers)
        self.assertEqual(len(await self._read(viewer, 4)), 4)
        self.assertEqual(record.epoch, 2, "a demand the record cannot reach is a seek, whoever "
                                          "issued it -- including the refresh of a marching reader")
        self.assertEqual((record.position_block_start, record.position_block_last),
                         (LIVE_COLD_BLOCK + 4, LIVE_COLD_BLOCK + 5),
                         "the series describes where its own blocks landed, and nothing in between")
        self.assertFalse(record.reaches(2_000),
                         "the middle of the film was never fetched, and may not read as measured")
        self.assertFalse(record.reaches(0), "nor does the head's series survive being walked past")
        self.assertTrue(record.reaches(LIVE_COLD_BLOCK + 4))
        self.assertFalse(_proven_at_position(record, 2_000),
                         "this is the answer the plan cut for the middle of the film gets, and the "
                         "head's two bytes must not be what it is sized from")
        await viewer.aclose()
        await head.aclose()

    async def test_the_advice_a_session_is_given_describes_the_region_that_session_is_in(self):
        """A head read of the same film may not make the viewer's buffering hint fast.

        ``get_adaptive_advice`` answers for a session, and a session is a place: the client is told
        how much to hold and how many connections to open.  Cut with no position, the answer follows
        whichever generation the record last held -- so three bytes of header read for a bound view at
        block 0, four thousand blocks below the viewer, turned a ``link_unproven`` 20 s into a
        ``fast_start`` 12 s and one download.  The transfer path was never poisoned by that (every
        real demand names its own block); the player was, which is the same rebuffer the reserve
        exists to prevent, asked of the client instead of of the server.
        """
        mgr, provider = self.manager(), _GatedProvider()
        self.addAsyncCleanup(mgr.close)
        self.addCleanup(provider.release_all)
        key = "tg:t:advice-position"
        viewer = mgr.stream(key, LIVE_COLD_BLOCK * LIVE_BLOCK, LIVE_BLOCK * 8, LIVE_TOTAL,
                            provider, account_id="acct-63", bitrate_bps=MEDIAN_BITRATE,
                            playback_session_id="sess-advice")
        self.assertEqual(len(await self._read(viewer, 6)), 6)
        record = mgr._key_rate_samples[key]
        self.assertGreaterEqual(record.block_index, LIVE_COLD_BLOCK + 4,
                                "the anchor marched with the blocks that landed in its cushion")

        head = mgr.stream(key, 0, LIVE_BLOCK * LIVE_HEAD_BLOCKS, LIVE_TOTAL, provider,
                          account_id="acct-63", bitrate_bps=MEDIAN_BITRATE)
        self.assertEqual(len(await self._read(head, LIVE_HEAD_BLOCKS)), LIVE_HEAD_BLOCKS)
        self.assertEqual(record.epoch, 1, "the head read opened a generation of its own")
        self.assertTrue(record.reaches(1))
        self.assertFalse(record.reaches(LIVE_COLD_BLOCK))

        advice = mgr.get_adaptive_advice(playback_session_id="sess-advice")
        self.assertEqual((advice["reason"], advice["target_buffer_seconds"]),
                         (RATE_UNPROVEN, MIDDLE_SECONDS),
                         "the viewer is told the truth about the region the viewer is watching")
        self.assertNotEqual(advice["recommended_profile"], "fast_start")
        self.assertEqual(mgr._session_position(key, "sess-advice"), LIVE_COLD_BLOCK + 4,
                         "the number came from the live window, not from what the client last said")
        await viewer.aclose()
        await head.aclose()

    async def test_a_read_of_the_head_leaves_the_viewer_where_the_viewer_is(self):
        """``track_position=False``: bytes *about* a file are not evidence of a place inside it.

        The series a viewer earns is expensive -- blocks of the cold region, to get past
        ``MIN_POSITION_SAMPLES_TO_SIZE`` -- and the deciding read of the same key used to spend it in
        one call.  An MP4 view is proved by fetching the *head of the stored file* (and, for a tail
        index, its end) while a viewer of that same key streams from block 4000: the demand opens at
        block 0, :meth:`ParallelTelegramStreamManager.note_position_change` reads that as a distance
        past the cushion, and the re-anchor it performs is a seek nobody made -- ``epoch`` forward,
        ``block_index`` at the header, the viewer's ``position_samples`` back to zero and its next plan
        cut from an unproven position.  That is buf65 P2; ``stream(track_position=False)`` is the
        answer, and :func:`playback_view._head_stream_kwargs` is the only caller that asks for it.

        The warm blocks are read from 4 rather than from 0 so that the head this case then asks for is
        bytes the manager has never served: a cache hit would let the read pass through without ever
        reaching the provider, and the claim would be about nothing.  The last third is the pair that
        makes the flag the thing under test rather than an inert keyword -- the same read, with
        tracking left on, does re-anchor.
        """
        from resolver import playback_view  # the seam itself, not a restatement of it

        mgr, provider = self.manager(), _GatedProvider()
        self.addAsyncCleanup(mgr.close)
        self.addCleanup(provider.release_all)
        key = "tg:t:track-position"
        viewer_kwargs = {"account_id": "acct-63", "bitrate_bps": MEDIAN_BITRATE,
                         "playback_session_id": "sess-track"}

        warm = mgr.stream(key, 4 * LIVE_BLOCK, LIVE_BLOCK * 3, LIVE_TOTAL, provider,
                          account_id="acct-63", bitrate_bps=MEDIAN_BITRATE, background=True)
        self.assertEqual(len(await self._read(warm, 3)), 3)
        viewer = mgr.stream(key, LIVE_COLD_BLOCK * LIVE_BLOCK, LIVE_BLOCK * 8, LIVE_TOTAL,
                            provider, **viewer_kwargs)
        self.assertEqual(len(await self._read(viewer, 6)), 6)

        record = mgr._key_rate_samples[key]
        anchored = (record.epoch, record.block_index, record.position_block_start,
                    record.position_block_last, record.position_samples, record.window_blocks)
        self.assertEqual(anchored[0], 1, "the viewer's own seek is the one generation this film has")
        self.assertEqual(anchored[2], LIVE_COLD_BLOCK, "the series begins where the viewer asked for")
        self.assertGreaterEqual(anchored[4], MIN_POSITION_SAMPLES_TO_SIZE,
                                "the cold region has readings of its own to size a plan from")
        self.assertTrue(record.proven_at_position)
        self.assertTrue(record.reaches(LIVE_COLD_BLOCK + 3))
        self.assertFalse(record.reaches(0), "and it says nothing about the header")
        self.assertFalse(_proven_at_position(record, 2_000))

        head_kwargs = playback_view._head_stream_kwargs(viewer_kwargs)
        self.assertIs(head_kwargs["track_position"], False,
                      "a deciding read may not be the thing that says where the film is watched")
        self.assertNotIn("playback_session_id", head_kwargs,
                         "streamqa38 B6: it is not the session's window either")
        self.assertEqual(head_kwargs["bitrate_bps"], MEDIAN_BITRATE,
                         "and it is still the same file, sized for the same item")

        samples_before = record.samples
        head = mgr.stream(key, 0, LIVE_BLOCK * LIVE_HEAD_BLOCKS, LIVE_TOTAL, provider, **head_kwargs)
        self.assertEqual(len(await self._read(head, LIVE_HEAD_BLOCKS)), LIVE_HEAD_BLOCKS)
        self.assertEqual([blk for blk in provider.landed if blk < 3], [0, 1, 2],
                         "the deciding read fetched its own blocks rather than being served from a "
                         "history this case had already filled")
        self.assertEqual(
            (record.epoch, record.block_index, record.position_block_start,
             record.position_block_last, record.position_samples, record.window_blocks), anchored,
            "the viewer kept the position, the cushion and the readings it had earned")
        self.assertGreaterEqual(record.samples, samples_before,
                                "the head may add a link reading of its own, and it may be too quick "
                                "to clear the rate floor; what it may not do is take one away")
        self.assertTrue(_proven_at_position(record, LIVE_COLD_BLOCK))
        self.assertGreaterEqual(mgr._session_position(key, "sess-track"), LIVE_COLD_BLOCK,
                                "the advice the session is given still points at the session")
        await head.aclose()

        tracked = mgr.stream(key, 0, LIVE_BLOCK * LIVE_HEAD_BLOCKS, LIVE_TOTAL, provider,
                             **{k: v for k, v in viewer_kwargs.items() if k != "playback_session_id"})
        self.assertEqual(len(await self._read(tracked, LIVE_HEAD_BLOCKS)), LIVE_HEAD_BLOCKS)
        self.assertEqual(record.epoch, anchored[0] + 1,
                         "the same blocks, asked for by a reader that did claim a position, are a seek")
        self.assertLess(record.block_index, LIVE_COLD_BLOCK,
                        "and the anchor moved to the header: this is the damage the flag prevents")
        await viewer.aclose()
        await tracked.aclose()
        await warm.aclose()


if __name__ == "__main__":
    unittest.main()
