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
This file drives it four ways:

* :class:`PositionSeries` -- what a seek restarts and what it deliberately keeps;
* :class:`PostSeekWindow` -- the ladder's answer at an unproven position, at a proven-slow one and
  at a proven-fast one, against the same delivery series with no seek in it;
* :class:`SyntheticLinkRuns` -- before/after playbacks of synthetic link shapes -- a cold region, a
  variable one, an ordinary file nobody seeks -- with the byte envelope pinned;
* :class:`ManagerPositionWiring` -- the horizon a demand has to cross, the plan cut at the open of a
  seeked reader, and the shipped ceiling over a run of post-seek samples.

No service, port, database, provider or media is involved: the link is arithmetic, the clocks are
the test's own, and nothing is activated.  Runs in two places.  Under CI, the whole file.  Offline
under ``testguard``, the policy classes only -- that runner stages files flat into a read-only tree
with no project package, so ``resolver.telegram_stream`` is not importable there and the manager
class is skipped rather than faked:

    .venv/bin/python -B -m unittest tests.test_buf61_post_seek_reserve -v
    ./testguard/testguard.sh tests/test_buf61_post_seek_reserve.py \\
        resolver/buffer_evidence.py tests/test_adapt40_evidence_gate.py
"""
from __future__ import annotations

import os
import time
import unittest

os.environ.setdefault("DATABASE_URL", "")

try:  # repo layout: the policy as shipped, inside the package
    from resolver.buffer_evidence import (
        LOW_HEADROOM_SECONDS,
        MIDDLE_SECONDS,
        MIN_POSITION_SAMPLES_TO_SIZE,
        RATE_UNPROVEN,
        SampleRecord,
        SourceEvidence,
        assess_source_evidence,
        reserve_window,
    )

    _REPO_PACKAGE = True
except ImportError:  # testguard: the same file staged flat next to this test
    from buffer_evidence import (
        LOW_HEADROOM_SECONDS,
        MIDDLE_SECONDS,
        MIN_POSITION_SAMPLES_TO_SIZE,
        RATE_UNPROVEN,
        SampleRecord,
        SourceEvidence,
        assess_source_evidence,
        reserve_window,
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


def _watched_record(rates, *, start_block=WARM_BLOCK, now=NOW, age=0.4, reanchor=False):
    """A record the way ``_record_block_rate_locked`` leaves it after real deliveries.

    ``rates`` are per-block delivered bits/s, oldest first, one block each at a consecutive block
    index, so ``block_index`` says where in the file the series was taken.
    """
    record = SampleRecord()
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
        # about -- adapt40 reviewed that answer and the seek gate leaves it alone.
        record = _watched_record(WARM_RUN, now=NOW - 1e6, reanchor=True)
        ev = assess_source_evidence(
            declared_bitrate_bps=MEDIAN_BITRATE, own_rate_bps=_ewma(WARM_RUN),
            own_record=record, process_rate_bps=_rate_for(40.0), now=NOW,
        )
        self.assertEqual(ev.rate_state, "inherited")
        self.assertTrue(ev.can_relax, "a prior is a statement about the box, not this position")
        self.assertIsNone(ev.position_rate_bps)
        self.assertEqual(_answer(ev), (12.0, 1, "fast_stable_link"))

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
                    self.assertLessEqual(run["requested_blocks"], 24)
                    for seconds, _workers, _reason in run["depths"]:
                        self.assertLessEqual(seconds, max(SHIPPED_SECONDS))
                        self.assertLessEqual(
                            _window_blocks(seconds, MEDIAN_BITRATE, BLOCK, 16), 16)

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

    #: The advice surface is frozen; the seek fix must not widen it.
    ADVICE_KEYS = {
        "recommended_profile", "target_buffer_seconds", "min_buffer_ms", "max_buffer_ms",
        "rebuffer_ms", "parallel_downloads", "reason", "memory_pressure", "ewma_throughput_mbps",
        "cancelled_post_seek_jobs", "cancelled_post_seek_bytes", "desired_buffer_seconds",
        "reserve_held", "reserve_transitions", "reserve_for_active_item",
        "abandoned_cancel_bytes", "advice_scope", "advice_bound",
    }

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
        self.assertTrue(mgr.note_position_change(key, last + horizon + 1))
        record = mgr._key_rate_samples[key]
        self.assertEqual((record.epoch, record.position_samples, record.block_index),
                         (1, 0, last), "re-anchoring is not a delivery")
        self.assertTrue(mgr.note_position_change(key, last - horizon - 1),
                        "a step back out of the cushion is the same seek")
        self.assertEqual(record.epoch, 2)
        self.assertFalse(mgr.note_position_change(key, last - horizon),
                         "inside the horizon again is inside the cushion again")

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
        first = mgr.get_adaptive_advice(playback_session_id="sess-buf61")
        self.assertEqual(first["recommended_profile"], "fast_start")
        self.assertTrue(mgr.note_position_change(key, COLD_BLOCK))
        advice = mgr.get_adaptive_advice(playback_session_id="sess-buf61")
        self.assertNotEqual(advice["recommended_profile"], "fast_start",
                            "the client is still told to buffer three seconds at a cold region")
        self.assertEqual(advice["target_buffer_seconds"], MIDDLE_SECONDS)
        self.assertEqual(advice["parallel_downloads"], WORKERS)
        self.assertEqual(set(advice), self.ADVICE_KEYS, "the advice payload grew a key")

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


if __name__ == "__main__":
    unittest.main()
