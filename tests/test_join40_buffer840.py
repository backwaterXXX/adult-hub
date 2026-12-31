"""join40 P0: one long synthetic run over the four things the .40 patches share.

adapt40 sizes the window from *believed* evidence, seek40 owns the lifecycle of a
cancelled attempt, scan40 throttles the crawl against the same playback lease, and
bufcheck40 keeps a hostile number out of the planner. Reviewed separately each looked
sound; the integration defects found in review (a parked reader re-demanding against a
closed manager, an unreadable state read buying a crawl admission) were only visible
where two of them meet. Nothing here plays media: the provider is a gated fake, the
crawl is a channel id with a virtual duration, and every clock that matters is injected.

Coverage, by the finding it pins:

* ``EvidenceBoundaryTests`` - bufcheck40 P2-b/P3 (an int beyond float range, ``0``,
  text, and the exact-3.0 spread edge that had no pinned case).
* ``ScannerStateReadTests`` - race40 R2 (a failed read must hold the pass, a genuinely
  young install must still move) and the one-admission-per-pass bound.
* ``ClosedManagerCancellationTests`` - race40 R1 (``close()`` may not buy a reader a
  whole demand deadline of stall) and R3 (a dead attempt stops counting the reader it
  died before serving).
* ``LongRunSoakTests`` - the released ladder, the worker floor and the byte ceilings
  across hundreds of plans, and sharing plus repeated cancellation across a long transfer.
* ``LeaseScanCompetitionTests`` - race40 R5: the lease, the crawl gate and a released
  session in one scenario, on the real cross-process ledger.
"""

from __future__ import annotations

import asyncio
import math
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

try:  # GitHub CI imports the package; testguard stages the modules flat.
    from resolver.buffer_evidence import (
        MAX_RATE_SPREAD_RATIO,
        SampleRecord,
        _positive_finite,
        assess_source_evidence,
        plausible_bitrate,
        reserve_window,
    )
    from sync import scanner_playback_yield as scan_yield
except ImportError:  # pragma: no cover - isolated sandbox staging
    from buffer_evidence import (  # type: ignore[no-redef]
        MAX_RATE_SPREAD_RATIO,
        SampleRecord,
        _positive_finite,
        assess_source_evidence,
        plausible_bitrate,
        reserve_window,
    )
    import scanner_playback_yield as scan_yield  # type: ignore[no-redef]

try:
    import resolver.telegram_stream as telegram_stream
    from resolver.telegram_stream import ParallelTelegramStreamManager, _Job
except Exception:  # pragma: no cover - needs the full checkout (GitHub CI)
    telegram_stream = None
    ParallelTelegramStreamManager = None
    _Job = None

try:
    from common import telegram_playback_activity as activity
except ImportError:  # pragma: no cover - isolated sandbox staging
    try:
        import telegram_playback_activity as activity  # type: ignore[no-redef]
    except Exception:  # pragma: no cover - needs the full checkout (GitHub CI)
        activity = None
except Exception:  # pragma: no cover - needs the full checkout (GitHub CI)
    activity = None

needs_stream = unittest.skipUnless(
    ParallelTelegramStreamManager is not None, "needs resolver.telegram_stream (GitHub CI)")
needs_ledger = unittest.skipUnless(
    activity is not None, "needs common.telegram_playback_activity (GitHub CI)")

#: Every depth the released ``compute_stream_buffer_plan`` can advertise.  A level
#: outside this set is the fourth rung adapt40 promised it would never add.
RELEASED_LADDER = frozenset({8.0, 12.0, 16.0, 20.0, 36.0, 40.0})
#: Reasons the planner is allowed to name.  Anything new means a policy branch appeared.
KNOWN_REASONS = frozenset({
    "declared", "missing", "default", "bitrate_implausible", "bitrate_contradicted",
    "link_unproven", "balanced", "low_headroom", "unstable_link", "memory_pressure",
    "balanced_memory", "background", "disabled", "hysteresis_hold",
})

BLOCK = 1024
READ_AHEAD_BLOCKS = 4
TOTAL_BLOCKS = 400
TOTAL = BLOCK * TOTAL_BLOCKS
KEY = "tg:chan:7:doc:409600"


def byte_at(position: int) -> int:
    return (position * 31 + 11) % 247


def data(offset: int, length: int) -> bytes:
    return bytes(byte_at(offset + i) for i in range(length))


# --------------------------------------------------------------------------
# bufcheck40: inputs the planner must refuse rather than raise or believe


class EvidenceBoundaryTests(unittest.TestCase):
    def test_an_int_beyond_float_range_is_unbelieved_not_raised(self):
        """bufcheck40 P2-b: float(2**1024) raised OverflowError out of the planner."""
        for hostile in (2 ** 1024, 10 ** 400, -(2 ** 1024)):
            self.assertIsNone(_positive_finite(hostile), repr(hostile))
            self.assertIsNone(plausible_bitrate(hostile), repr(hostile))
        evidence = assess_source_evidence(
            declared_bitrate_bps=2 ** 1024, own_rate_bps=2 ** 1024,
            own_record=None, process_rate_bps=None, now=100.0)
        self.assertIsNone(evidence.bitrate_bps)
        self.assertEqual(evidence.bitrate_state, "missing", "unrepresentable is un-declared")
        target = reserve_window(evidence, instability=0.0, workers=3)
        self.assertEqual((target.buffer_seconds, target.stream_workers), (20.0, 3),
                         "an unrepresentable bitrate is a missing bitrate, nothing worse")

    def test_zero_text_and_signs_all_stay_unbelieved(self):
        for unusable in (0, 0.0, -1, "2400000", True, False, None, {}, [], float("nan"),
                         float("inf"), -float("inf")):
            self.assertIsNone(_positive_finite(unusable), repr(unusable))

    def test_the_spread_edge_is_exclusive_and_symmetric(self):
        """bufcheck40 pinned gap: exactly MAX_RATE_SPREAD_RATIO is not a swing."""
        record = SampleRecord(samples=3, last_seen=100.0, last_rate_bps=3_000_000.0)
        edge = assess_source_evidence(
            declared_bitrate_bps=2_400_000, own_rate_bps=3_000_000.0,
            own_record=record, process_rate_bps=3_000_000.0, now=100.0)
        self.assertTrue(edge.can_relax, "the boundary itself must not flip the answer")
        over = assess_source_evidence(
            declared_bitrate_bps=2_400_000, own_rate_bps=3_000_000.0 * (MAX_RATE_SPREAD_RATIO + 0.001),
            own_record=record, process_rate_bps=3_000_000.0, now=100.0)
        self.assertFalse(over.can_relax, "a swinging link may not buy depth back")

    def test_a_sustained_delivery_far_over_the_declaration_is_named_not_sized(self):
        """bufcheck40 P2-a: the contradiction branch answers as unknown, never shallower."""
        record = SampleRecord(samples=6, last_seen=100.0, last_rate_bps=260_000_000.0)
        evidence = assess_source_evidence(
            declared_bitrate_bps=2_400_000, own_rate_bps=260_000_000.0,
            own_record=record, process_rate_bps=260_000_000.0, now=100.0)
        self.assertEqual(evidence.bitrate_state, "bitrate_contradicted")
        self.assertIsNone(evidence.bitrate_bps)
        target = reserve_window(evidence, instability=0.0, workers=4)
        self.assertGreaterEqual(target.buffer_seconds, 20.0,
                                "a contradicted item may not buy a shallower window")
        self.assertEqual(target.stream_workers, 4)


# --------------------------------------------------------------------------
# scan40 helpers: virtual clock, real gates, no sleeps


class _Clock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += float(seconds)


class _Holder:
    """A viewer that will not leave, so every decision is made under a live lease."""

    def __call__(self) -> bool:
        return True


class _Channel:
    def __init__(self, cid: str) -> None:
        self.id = cid


class _StateConn:
    def __init__(self, state, error=None) -> None:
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


def _crawl_like_sync(ordered, gate):
    """Mirror sync_orchestration: the pass defers its tail at the very first refusal."""
    admitted = []
    for index, channel in enumerate(ordered):
        if gate is not None and not gate.may_crawl(channel.id):
            return admitted, len(ordered) - index
        admitted.append(channel.id)
        if gate is not None:
            gate.note_crawled()
    return admitted, 0


# --------------------------------------------------------------------------
# race40 R2: "history unknown" from a failed read is not a licence to crawl


class ScannerStateReadTests(unittest.TestCase):
    def test_the_fail_open_dict_contract_is_unchanged(self):
        """Only the pair distinguishes; ``channel_advances`` still never raises."""
        broken = _StateConn({"a": 1.0}, error=RuntimeError("connection lost"))
        self.assertEqual(scan_yield.channel_advances(broken, ["a"]), {})
        self.assertEqual(scan_yield.channel_advances(None, ["a"]), {})
        self.assertEqual(scan_yield.crawl_state(broken, ["a"]), ({}, False))
        self.assertEqual(scan_yield.crawl_state(_StateConn({"a": 5.0}), ["a", "b"]),
                         ({"a": 5.0, "b": None}, True))
        self.assertEqual(scan_yield.crawl_state(None, []), ({}, True),
                         "nothing to ask is not a failed read")

    def test_an_unanswered_read_holds_the_pass_instead_of_spending_the_allowance(self):
        clock = _Clock(0.0)
        ordered, gate = scan_yield.plan_crawl(
            [_Channel(cid) for cid in "abc"], conn=_StateConn({}, error=RuntimeError("x")),
            playback_active=_Holder(), yield_config=_settings(park=30.0, max_hold=300.0),
            clock=clock, sleep=clock.sleep, now=1000.0)
        self.assertEqual([ch.id for ch in ordered], ["a", "b", "c"], "an empty read cannot order")
        self.assertEqual(gate.summary()["history_known"], 0)
        admitted, deferred = _crawl_like_sync(ordered, gate)
        self.assertEqual(admitted, [], "a broken bookkeeping read is not viewer consent")
        self.assertEqual(deferred, 3)
        self.assertEqual(gate.allowance_used, 0)
        self.assertLessEqual(clock.now, 30.0 + 1e-9,
                             "one park is the pass's whole wait, not one per channel")

    def test_a_read_that_answered_empty_is_a_young_install_and_still_moves(self):
        clock = _Clock(0.0)
        _ordered, gate = scan_yield.plan_crawl(
            [_Channel(cid) for cid in "ab"], conn=_StateConn({}),
            playback_active=_Holder(), yield_config=_settings(park=0.0, max_hold=300.0),
            clock=clock, sleep=clock.sleep, now=1000.0)
        self.assertEqual(gate.summary()["history_known"], 1)
        self.assertTrue(gate.may_crawl("a"), "an install with no history must still be crawled")
        self.assertEqual(gate.allowance_used, 1)

    def test_one_admission_is_the_whole_allowance_budget_of_a_pass(self):
        """A crawl longer than its own hold window may not re-buy work channel by channel."""
        clock = _Clock(0.0)
        gate = scan_yield.ScannerPlaybackGate(
            playback_active=_Holder(), yield_config=_settings(park=10.0, max_hold=60.0),
            clock=clock, sleep=clock.sleep, last_advance_age=0.0)
        admitted = [gate.may_crawl(f"ch{i}") for i in range(8)]
        self.assertEqual(admitted, [False, False, False, False, False, True, False, False])
        self.assertEqual(gate.allowance_used, 1)
        self.assertEqual(gate.held_channels, 7)

    def test_a_gate_with_no_state_read_at_all_still_yields_to_the_viewer(self):
        """The legacy crawl has no per-channel row to age from: one admission, then defer."""
        clock = _Clock(0.0)
        ordered, gate = scan_yield.plan_crawl(
            [f"ch{i}" for i in range(12)], playback_active=_Holder(),
            yield_config=_settings(park=5.0, max_hold=600.0), key=str,
            clock=clock, sleep=clock.sleep)
        self.assertEqual(gate.summary()["history_known"], 1, "nothing to ask is not a failed read")
        admitted, deferred = _crawl_like_sync(
            [_Channel(cid) for cid in ordered], gate)
        self.assertEqual(len(admitted), 1, f"legacy crawl advanced {admitted}")
        self.assertEqual(deferred, 11)


# --------------------------------------------------------------------------
# race40 R1/R3: a cancelled attempt is finished as far as a reader is concerned


def make_manager(**overrides):
    cfg = {
        "workers": 3,
        "global_workers": 6,
        "block_size": BLOCK,
        "read_ahead_bytes": BLOCK * READ_AHEAD_BLOCKS,
        "max_cache_bytes": BLOCK * 64,
        "cache_ttl_seconds": 120,
    }
    cfg.update(overrides)
    return ParallelTelegramStreamManager(**cfg)


class GatedFetch:
    """Fake provider: one gate per block, and a cancellation that takes time to land."""

    def __init__(self):
        self.requests: list[tuple[int, int]] = []
        self.gates: dict[int, asyncio.Event] = {}
        self.cancelled: list[int] = []
        self.death = asyncio.Event()
        self.holds_death = True

    async def __call__(self, offset: int, length: int) -> bytes:
        blk = offset // BLOCK
        self.requests.append((offset, length))
        gate = self.gates.setdefault(blk, asyncio.Event())
        try:
            await gate.wait()
        except asyncio.CancelledError:
            self.cancelled.append(blk)
            if self.holds_death:
                await self.death.wait()
            raise
        return data(offset, length)

    def release(self, *blks: int) -> None:
        for blk in blks:
            self.gates.setdefault(blk, asyncio.Event()).set()

    def release_all(self) -> None:
        self.death.set()
        for blk in range(TOTAL_BLOCKS + 8):
            self.gates.setdefault(blk, asyncio.Event()).set()

    def let_die(self) -> None:
        self.death.set()

    @property
    def blocks(self) -> list[int]:
        return [offset // BLOCK for offset, _ in self.requests]

    def count(self, blk: int) -> int:
        return self.blocks.count(blk)


async def settle(steps: int = 200) -> None:
    """Let every ready callback run; no wall-clock timers are involved."""
    for _ in range(steps):
        await asyncio.sleep(0)


async def bounded(gen, out: list, count: int, timeout: float = 20.0,
                  notes: list | None = None) -> str:
    """``drive`` under a wall-clock bound, so a stall is an outcome and not a hung job."""
    task = asyncio.create_task(drive(gen, out, count, notes))
    done, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return "timeout"
    return task.result()


async def drive(gen, out: list, count: int, notes: list | None = None) -> str:
    """Pull ``count`` chunks, naming how the stream ended instead of re-raising.

    ``cancelled`` can only mean a CancelledError the manager itself produced: this test
    never cancels a reader task, so a real client disconnect cannot hide in here.
    """
    target = len(out) + count
    while len(out) < target:
        try:
            out.append(await gen.__anext__())
        except StopAsyncIteration:
            return "ended"
        except asyncio.CancelledError:
            return "cancelled"
        except Exception as exc:
            # A reader that ended in error is an observation, not a test crash. The
            # assertion that allows the endings says which one it got, and keeps the
            # exception text: a bare "error" would be a finding nobody can act on.
            if notes is not None:
                notes.append(f"{type(exc).__name__}: {exc}")
            return "error"
    return "ok"


@needs_stream
class ClosedManagerCancellationTests(unittest.IsolatedAsyncioTestCase):
    maxDiff = None

    async def asyncSetUp(self):
        self.fetch = GatedFetch()
        self.managers: list[ParallelTelegramStreamManager] = []
        self.tasks: list[asyncio.Task] = []
        self.gens = []

    def new_manager(self, **overrides):
        mgr = make_manager(**overrides)
        self.managers.append(mgr)
        return mgr

    async def asyncTearDown(self):
        self.fetch.release_all()
        for _ in range(400):
            if all(t.done() for t in self.tasks):
                break
            await asyncio.sleep(0)
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for gen in self.gens:
            await gen.aclose()
        for mgr in self.managers:
            await mgr.close()

    async def test_close_ends_a_parked_reader_instead_of_re_demanding_into_a_dead_manager(
            self):
        """race40 R1: close() cancelled the attempt without owning that it had."""
        mgr = self.new_manager(demand_wait_deadline_seconds=30.0)
        out: list[bytes] = []
        gen = mgr.stream(KEY, 0, BLOCK * 2, TOTAL, self.fetch, job_key="acc1",
                         account_id="acc1", playback_session_id="s1")
        self.gens.append(gen)
        self.fetch.release(0)
        self.assertEqual("ok", await drive(gen, out, 1))
        await settle()
        parked = asyncio.create_task(drive(gen, out, 1))
        self.tasks.append(parked)
        await settle()
        self.assertEqual(1, self.fetch.count(1), "the reader never got parked on a live trip")

        self.fetch.holds_death = False  # the stall under test is the reader's, not the death's
        started = time.monotonic()
        await mgr.close()
        self.assertLess(time.monotonic() - started, 10.0, "close() itself stopped being bounded")
        done, pending = await asyncio.wait({parked}, timeout=5)
        self.assertEqual(set(), pending,
                         "a parked reader was left to learn about the closed manager alone")
        self.assertIn(parked.result(), ("error", "ended"),
                      "close() handed the reader a bare cancellation, or a retry it cannot win")
        self.assertLess(time.monotonic() - started, 10.0,
                        "the reader paid the demand deadline instead of ending at close()")
        self.assertEqual(1, self.fetch.count(1),
                         "the closed manager was asked for a second trip nobody will serve")
        self.assertEqual([], list(mgr._jobs), "an attempt survived close() in the queue")

    async def test_close_marks_every_cancelled_attempt_as_undeliverable(self):
        mgr = self.new_manager()
        self.fetch.holds_death = False
        out: list[bytes] = []
        gen = mgr.stream(KEY, 0, None, TOTAL, self.fetch, job_key="acc1",
                         account_id="acc1", playback_session_id="s1")
        self.gens.append(gen)
        self.tasks.append(asyncio.create_task(drive(gen, out, 9999)))
        self.fetch.release(0, 1, 2, 3, 4)
        await settle()
        live = [j for j in mgr._jobs.values() if not j.future.done()]
        self.assertTrue(live, "nothing was in flight to close over")
        await mgr.close()
        self.assertTrue(all(j.cancel_ordered for j in live),
                        "a trip close() killed still advertised itself as resumable")

    async def test_a_dead_attempt_stops_counting_the_reader_it_cannot_serve(self):
        """race40 R3: the retry left the token behind in the corpse's consumer set."""
        mgr = self.new_manager()
        loop = asyncio.get_running_loop()

        def never(offset: int, length: int):
            return loop.create_future()

        job = _Job("acc1", 9, 9 * BLOCK, BLOCK, never, priority=0, cache_key=KEY,
                   account_id="acc1")
        token = object()
        job.consumers.add(token)
        job.demand_consumers.add(token)
        job.future.cancel()
        registered = {("acc1", 8): job, ("acc1", 9): job}

        async with mgr._lock:
            mgr._retire_dead_attempt_locked(job, token, registered)

        self.assertEqual(set(), job.consumers,
                         "the dying attempt still believed it had a reader")
        self.assertEqual(set(), job.demand_consumers)
        self.assertEqual([], list(registered), "the dead attempt kept a registration slot")
        self.assertTrue(job.abandoned, "a block nobody waits for is still marked wanted")

    async def test_retiring_a_dead_attempt_spends_nobody_elses_pin(self):
        """Unpinning belongs to the completion that granted it, never to a death."""
        mgr = self.new_manager()
        loop = asyncio.get_running_loop()

        def never(offset: int, length: int):
            return loop.create_future()

        job = _Job("acc1", 3, 3 * BLOCK, BLOCK, never, priority=0, cache_key=KEY)
        token = object()
        job.consumers.add(token)
        job.pin_owned.add(token)
        async with mgr._lock:
            mgr._retire_dead_attempt_locked(job, token, {("acc1", 3): job})
            cached = mgr._cache.get((KEY, 3))
        self.assertEqual(set(), job.pin_owned, "the retry must not carry a pin it never used")
        self.assertIsNone(cached, "there was no entry to release, and retiring it must not crash")


# --------------------------------------------------------------------------
# the long synthetic run


class _ShiftedTime:
    """``time`` with an offset monotonic clock: aging without waiting for it."""

    def __init__(self) -> None:
        self.offset = 0.0

    def monotonic(self) -> float:
        return time.monotonic() + self.offset

    def time(self) -> float:
        return time.time()


@needs_stream
class LongRunSoakTests(unittest.IsolatedAsyncioTestCase):
    """A long run of decisions, and a long transfer with seeks and shared blocks.

    Only the loop is scripted; no test here waits on wall-clock timers, so the whole
    soak repeats deterministically.
    """

    async def asyncSetUp(self):
        self.clock = _ShiftedTime()
        self.fetch = GatedFetch()
        self.fetch.holds_death = False
        self.gens = []
        self.tasks = []

    async def asyncTearDown(self):
        self.fetch.release_all()
        for gen in self.gens:
            await gen.aclose()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.mgr.close()

    async def test_the_ladder_and_the_ceilings_hold_over_a_thousand_plans(self):
        """Pure policy, 400 films x 3 rounds: never a fourth rung, never extra workers."""
        self.mgr = make_manager()
        self.addAsyncCleanup(self.mgr.close)
        default_blocks = self.mgr.read_ahead_bytes // self.mgr.block_size
        declared = [None, 0, 200_000, 2_400_000, 56_000_000, 120_000_000, 2 ** 70, "4M"]
        seen: set[float] = set()
        reasons: set[str] = set()
        rounds = 0
        with patch.object(telegram_stream, "time", self.clock):
            for key_index in range(400):
                key = f"film-{key_index}"
                self.mgr._record_block_rate_locked(key, BLOCK, 0.02)
                self.mgr._record_block_rate_locked(key, BLOCK * 2, 0.05)
                if key_index % 5 == 0:
                    self.clock.offset += 60.0  # the backend idles between films
                for bitrate in declared:
                    for instability in (0.0, 0.5, 1.0):
                        for cache_fill in (0.0, 0.7, 0.95):
                            self.mgr._current_cache_bytes = int(
                                self.mgr.max_cache_bytes * cache_fill)
                            plan = self.mgr.compute_stream_buffer_plan(
                                key=key, bitrate_bps=bitrate)
                            rounds += 1
                            seen.add(plan.buffer_seconds)
                            reasons.add(plan.reason)
                            self.assertTrue(
                                plan.buffer_seconds in RELEASED_LADDER,
                                f"invented depth {plan.buffer_seconds} for {key} @ {bitrate}")
                            self.assertTrue(1 <= plan.stream_workers <= self.mgr.workers,
                                            f"workers left the configured band: {plan}")
                            self.assertTrue(0 <= plan.read_ahead_blocks <= default_blocks,
                                            f"read-ahead outran its budget: {plan}")
                            self.assertTrue(math.isfinite(plan.buffer_seconds))
                self.assertLessEqual(len(self.mgr._key_rate_samples), 128, key)
                self.assertLessEqual(len(self.mgr._key_throughput_bps), 128, key)
        self.mgr._current_cache_bytes = 0
        self.assertEqual(rounds, 400 * len(declared) * 3 * 3)
        self.assertTrue(seen <= RELEASED_LADDER,
                        f"the policy invented a depth: {sorted(seen - RELEASED_LADDER)}")
        self.assertTrue(reasons <= KNOWN_REASONS,
                        f"unknown plan reasons: {sorted(reasons - KNOWN_REASONS)}")
        self.assertGreater(len(seen), 1, "the matrix never exercised the ladder at all")

    async def test_the_reserve_never_breaks_its_ceiling_while_evidence_oscillates(self):
        """adapt40 refreshes the plan every fourth block: the committed depth stays clamped."""
        self.mgr = make_manager()
        self.addAsyncCleanup(self.mgr.close)
        default_blocks = self.mgr.read_ahead_bytes // self.mgr.block_size
        committed: list[float] = []
        with patch.object(telegram_stream, "time", self.clock):
            for step in range(600):
                self.mgr._record_block_rate_locked(KEY, BLOCK * 8,
                                                   0.005 if step % 3 else 4.0)
                self.clock.offset += 1.0
                self.mgr._reserved_inflight_bytes = (
                    self.mgr.max_cache_bytes // 2 if step % 7 == 0 else 0)
                plan = self.mgr.committed_stream_buffer_plan(key=KEY, bitrate_bps=2_400_000)
                committed.append(plan.buffer_seconds)
                self.assertTrue(plan.buffer_seconds in RELEASED_LADDER, plan)
                self.assertTrue(0 <= plan.read_ahead_blocks <= default_blocks, plan)
        self.assertGreater(len(set(committed)), 1, "the window never moved, so nothing was tested")
        self.assertEqual(set(committed) - RELEASED_LADDER, set())
        self.mgr._reserved_inflight_bytes = 0

    async def test_shared_blocks_survive_repeated_seek_cancellation(self):
        """Three readers advance together through 40 blocks while a fourth keeps jumping."""
        # Margins chosen so that a stall here can only be the manager's: the cache is far
        # larger than the resident set, so eviction pressure cannot be mistaken for a defect,
        # and the demand deadline is longer than the test's own wall bound, which is what has
        # to report a reader that stopped making progress.
        self.mgr = make_manager(demand_wait_deadline_seconds=25.0, max_cache_bytes=BLOCK * 256)
        self.addAsyncCleanup(self.mgr.close)
        steady: list[list[bytes]] = [[], [], []]
        gens = [self.mgr.stream(KEY, 0, BLOCK * 40, TOTAL, self.fetch, job_key="acc1",
                                account_id="acc1", playback_session_id=f"s{i}")
                for i in range(3)]
        self.gens.extend(gens)
        outcomes: list[str] = []
        jump_outcomes: list[str] = []
        notes: list[str] = []
        jump_notes: list[str] = []
        margin = READ_AHEAD_BLOCKS + 5
        # The window every reader opens on. Leaving block 0 closed, as an earlier draft of this
        # test did, makes all three wait on a gate nobody opens: the run then measures nothing
        # and reports it as a starved reader.
        self.fetch.release(*range(0, margin))
        await settle(20)
        for index, gen in enumerate(gens):
            outcomes.append(await bounded(gen, steady[index], 1, notes=notes))
        for blk in range(1, 40):
            # Every block the readers may ask for next is open, including the whole read-ahead
            # window; blocks past that stay closed, so the run remains demand-driven and the
            # provider call count still means something.
            self.fetch.release(*range(blk, blk + margin))
            await settle(60)
            for index, gen in enumerate(gens):
                if len(steady[index]) <= blk:
                    outcomes.append(await bounded(gen, steady[index], 1, notes=notes))
            if blk % 5 == 0:  # a fourth session jumps past the shared window
                jumper = self.mgr.stream(KEY, BLOCK * 200, BLOCK * 2, TOTAL, self.fetch,
                                         job_key="acc1", account_id="acc1",
                                         playback_session_id=f"jump{blk}")
                self.fetch.release(*range(200, 200 + margin))
                jump_outcomes.append(await bounded(jumper, [], 1, notes=jump_notes))
                await jumper.aclose()
                await settle(40)
        # Named endings, asserted as a set: "error" and "ended" are as fatal as "timeout", and
        # silently tolerating them is what turned a first stalled reader into a vague complaint
        # about a starved reader forty assertions later.
        self.assertEqual(set(outcomes), {"ok"},
                         f"a steady reader ended as {sorted(set(outcomes))}: {notes[:4]}; "
                         f"provider saw blocks {self.fetch.blocks[:8]} of 40 pulled, "
                         f"queue={len(self.mgr._jobs)}")
        self.assertEqual(set(jump_outcomes), {"ok"},
                         f"the jumping session ended as {sorted(set(jump_outcomes))}: "
                         f"{jump_notes[:4]}")
        # One trip per block, plus exactly one for every attempt a seek cancelled on the way
        # to it. Counting provider calls alone conflated the two: three readers arriving for
        # one block still cost a single fetch, and only a dead attempt may make the same
        # block be asked for again.
        overpaid = {blk: self.fetch.count(blk) for blk in range(1, 40)
                    if self.fetch.count(blk) > 1 + self.fetch.cancelled.count(blk)}
        self.assertEqual(overpaid, {},
                         "a block was fetched again with no cancelled attempt to blame")
        for index, out in enumerate(steady):
            # Not "made some progress": the shared range is 40 blocks, and three readers that
            # never paid twice for one block must each receive all forty, in order, intact.
            self.assertEqual(len(out), 40, f"steady reader {index} got {len(out)} of 40 chunks")
            self.assertEqual(data(0, BLOCK * len(out)), b"".join(out))
        self.assertLessEqual(self.mgr._current_cache_bytes, self.mgr.max_cache_bytes)
        self.assertTrue(math.isfinite(float(self.mgr._reserved_inflight_bytes)))

    async def test_a_hundred_cancelled_attempts_leave_no_queue_or_reservation_debt(self):
        self.mgr = make_manager(demand_wait_deadline_seconds=8.0)
        self.addAsyncCleanup(self.mgr.close)
        self.fetch.release_all()
        self.fetch.holds_death = False
        endings: list[str] = []
        for attempt in range(100):
            out: list[bytes] = []
            gen = self.mgr.stream(KEY, BLOCK * (attempt * 3), BLOCK * 3, TOTAL, self.fetch,
                                  job_key="acc1", account_id="acc1",
                                  playback_session_id=f"c{attempt}")
            endings.append(await bounded(gen, out, 1))
            await gen.aclose()
            await settle(20)
        self.assertNotIn("cancelled", endings, "an open/close cycle leaked a bare cancellation")
        self.assertNotIn("error", endings, "a scripted open/close cycle errored the response")
        self.assertNotIn("timeout", endings, "a released block never reached its reader")
        self.assertLessEqual(len(self.mgr._jobs), 40,
                             "abandoned attempts stayed in the queue")
        self.assertLessEqual(self.mgr._reserved_inflight_bytes, self.mgr.max_cache_bytes)
        self.assertLessEqual(len(self.mgr._fetches_by_block), TOTAL_BLOCKS)

    async def test_manager_evidence_relaxes_until_the_link_swings(self):
        """The manager's own bookkeeping: it believes a fresh reading of its film, doubts a
        swinging one, and has nothing to say about a stale reading or an unfetched film."""
        self.mgr = make_manager()
        self.addAsyncCleanup(self.mgr.close)
        with patch.object(telegram_stream, "time", self.clock):
            self.mgr._record_block_rate_locked("film-a", BLOCK * 8, 0.01)
            own = self.mgr._source_evidence("film-a", 2_400_000)
            self.assertEqual(own.rate_state, "own")
            self.assertEqual(own.samples, 1)
            # One fresh reading of delivered bytes is the released belief, which adapt40 pins
            # directly (test_a_single_sample_is_not_enough_to_call_a_bitrate_a_fault); the
            # manager must not smuggle in a stricter gate than the policy it delegates to.
            self.assertTrue(own.can_relax, "the manager disbelieved its own fresh measurement")
            # The next block barely moved. The average it leaves behind still says "fast", so
            # only the spread can catch it, and a caught swing keeps the depth.
            self.mgr._record_block_rate_locked("film-a", BLOCK, 0.5)
            swung = self.mgr._source_evidence("film-a", 2_400_000)
            self.assertEqual((swung.rate_state, swung.samples), ("own", 2))
            self.assertFalse(swung.can_relax, "a swinging link is not a settled one")
            self.clock.offset += 10_000.0
            aged = self.mgr._source_evidence("film-a", 2_400_000)
            self.assertEqual(aged.rate_state, "none",
                             "a reading from long ago describes a link nobody fetched on")
            self.assertFalse(aged.can_relax)
            other = self.mgr._source_evidence("film-b", 2_400_000)
            self.assertEqual(other.rate_state, "none", "an unfetched film has no link")
            self.assertEqual(other.samples, 0)
            self.assertFalse(other.can_relax)


# --------------------------------------------------------------------------
# race40 R5: the lease and the crawl gate, on the real ledger


@needs_ledger
class LeaseScanCompetitionTests(unittest.TestCase):
    """The gate reads the same cross-process ledger a real session heartbeats into."""

    LEASE_SECONDS = "30"
    GRACE_SECONDS = "2"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="join40-")
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "playbacks.json")
        self.env = {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": self.path,
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": self.LEASE_SECONDS,
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": self.GRACE_SECONDS,
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "PLAYBACK_PRIORITY_POLL_SECONDS": "1",
            "SYNC_SCAN_PLAYBACK_PARK_SECONDS": "20",
            "SYNC_SCAN_PLAYBACK_MAX_HOLD_SECONDS": "120",
        }
        self.clock = _Clock(0.0)
        self._open: list[str] = []

    def _context(self, **extra):
        env = dict(self.env)
        env.update(extra)
        return patch.dict(os.environ, env, clear=False), patch.object(activity, "_now", self.clock)

    def _run(self, body, **extra):
        first, second = self._context(**extra)
        with first, second:
            try:
                body()
            finally:
                # Released while the ledger path is still this test's: a cleanup that
                # runs after the env is restored would write to the shipped default.
                for handle in self._open:
                    activity.end_playback(handle)
                self._open.clear()

    def test_the_crawl_waits_for_a_live_session_then_walks_the_rest_of_the_pass(self):
        def body():
            handle = activity.begin_playback()
            gate = scan_yield.ScannerPlaybackGate(
                playback_active=activity.has_active_playback,
                yield_config=_settings(park=20.0, max_hold=120.0, poll=1.0),
                clock=self.clock, sleep=self.clock.sleep, last_advance_age=0.0)
            self.assertFalse(gate.may_crawl("ch00"), "a viewer holds the lease")
            self.assertEqual(gate.allowance_used, 0, "holding is not an anti-starvation favour")
            activity.end_playback(handle)
            self.clock.now += 3.0  # the release grace, in the ledger's own clock
            self.assertTrue(gate.may_crawl("ch01"), "the pass stayed parked past its lease")
            self.assertTrue(gate.may_crawl("ch02"), "after the viewer, the crawl is unbothered")
            self.assertEqual(gate.allowance_used, 0)

        self._run(body)

    def test_a_session_that_never_released_is_bounded_by_the_lease_ttl(self):
        """A reader killed mid-stream never reaches end_playback: only the TTL frees us."""
        def body():
            activity.begin_playback()
            gate = scan_yield.ScannerPlaybackGate(
                playback_active=activity.has_active_playback,
                yield_config=_settings(park=20.0, max_hold=120.0, poll=1.0),
                clock=self.clock, sleep=self.clock.sleep, last_advance_age=0.0)
            self.assertFalse(gate.may_crawl("ch00"))
            self.clock.now = float(self.LEASE_SECONDS) + 1.0
            self.assertTrue(gate.may_crawl("ch01"),
                            "an abandoned lease held the crawl past its own TTL")

        self._run(body)

    def test_an_unreadable_state_read_never_buys_work_while_a_session_is_live(self):
        def body():
            handle = activity.begin_playback()
            self._open.append(handle)
            ordered, gate = scan_yield.plan_crawl(
                [_Channel(f"ch{i}") for i in range(12)],
                conn=_StateConn({}, error=RuntimeError("state table unreachable")),
                playback_active=activity.has_active_playback,
                yield_config=_settings(park=15.0, max_hold=60.0, poll=1.0),
                clock=self.clock, sleep=self.clock.sleep, now=self.clock.now)
            admitted, deferred = _crawl_like_sync(ordered, gate)
            self.assertEqual(admitted, [], "the crawl worked for a viewer it should have yielded to")
            self.assertEqual(deferred, 12)
            self.assertEqual(gate.allowance_used, 0)
            self.assertLessEqual(self.clock.now, 15.0 + 1e-9)

        self._run(body)

    def test_the_switch_off_restores_the_crawl_exactly(self):
        def body():
            handle = activity.begin_playback()
            self._open.append(handle)
            ordered, gate = scan_yield.plan_crawl(
                [_Channel(f"ch{i}") for i in range(3)], conn=_StateConn({}),
                playback_active=activity.has_active_playback,
                yield_config=_settings(enabled=False), clock=self.clock, sleep=self.clock.sleep)
            self.assertIsNone(gate)
            self.assertEqual([ch.id for ch in ordered], ["ch0", "ch1", "ch2"])
            self.assertEqual(self.clock.now, 0.0, "a disabled policy must not even park")

        self._run(body)

    def test_long_run_alternating_viewers_never_let_one_pass_take_the_library(self):
        """Ten scripted sessions across two virtual hours: bounded admissions, full recovery."""
        def body():
            state: dict[str, float | None] = dict.fromkeys([f"ch{i:02}" for i in range(12)])
            conn = _StateConn(state)
            crawls: list[tuple[float, str, bool]] = []
            handles: list[str] = []
            passes = 0
            settings = _settings(park=20.0, max_hold=300.0, poll=1.0)
            while self.clock.now < 7200.0 and passes < 40:
                passes += 1
                self._viewer_choreography(passes, handles)
                ordered, gate = scan_yield.plan_crawl(
                    [_Channel(cid) for cid in state], conn=conn,
                    playback_active=activity.has_active_playback,
                    yield_config=settings, clock=self.clock, sleep=self.clock.sleep,
                    now=self.clock.now)
                for index, channel in enumerate(ordered):
                    active = activity.has_active_playback()
                    if gate is not None and not gate.may_crawl(channel.id):
                        break
                    crawls.append((round(self.clock.now, 2), channel.id, active))
                    state[channel.id] = self.clock.now
                    if gate is not None:
                        gate.note_crawled()
                    self.clock.now += 25.0
                for handle in handles:
                    activity.refresh_playback(handle)
            for handle in list(handles):
                activity.end_playback(handle)

            self.assertGreaterEqual(passes, 20, "the soak never got long")
            self.assertGreaterEqual(len(crawls), 60, "the catalog starved instead of yielding")
            during = [row for row in crawls if row[2]]
            self.assertLessEqual(len(during), passes,
                                 "more channels advanced during leases than there were passes")
            self.assertTrue(all(stamp is not None for stamp in state.values()),
                            "a channel never recovered after the viewers left")
            self.assertTrue(math.isfinite(gate.parked_seconds) and gate.parked_seconds >= 0.0)

        self._run(body)

    def _viewer_choreography(self, passes: int, handles: list[str]) -> None:
        """Sessions begin, are held open, and are abandoned on a script, never on timing."""
        if passes in (2, 5, 9, 14, 20):
            handles.append(activity.begin_playback())
        if handles and passes % 4 == 0:
            activity.refresh_playback(handles[-1])
        if handles and passes % 6 == 0:
            activity.end_playback(handles.pop(0))


if __name__ == "__main__":
    unittest.main()
