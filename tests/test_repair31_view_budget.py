"""gate31 G31-2: the retained ceiling has to count what a decided view really holds.

``_MAX_RETAINED_BYTES`` is a promise about RAM, and a promise nobody measures is not a bound. Two
things made it untrue: a layout was priced at its head alone, while the piece tables it keeps are a
third of the entry at the accepted span ceiling, and a fresh claim priced nothing at all until its
decision was published, so as many files as a caller named could be reading heads at once. These
tests hold the registry to the figure it advertises, with no server, no database and no media.
"""

from __future__ import annotations

import array
import asyncio
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).parent
sys.path.insert(0, str(_HERE))

from resolver import mp4_layout, playback_view

SESSION = "repair31-session"
PIECE_BYTES = 4096


def make_layout(pieces: int, head_len: int = 1024) -> mp4_layout.Layout:
    """A layout of exactly ``pieces`` table entries, so its cost is a fact and not an estimate."""
    return mp4_layout.Layout(
        header=bytes(head_len),
        file_size=head_len + PIECE_BYTES * pieces,
        metrics={"pieces": pieces},
        _virt=array.array("Q", range(pieces)),
        _phys=array.array("Q", range(pieces)),
        _run=array.array("Q", [PIECE_BYTES] * pieces))


def file_id(index: int) -> tuple:
    return (f"repair31:ref:{index}", f"tg:file:{index}", 10 ** 9)


class budget:
    """The two knobs the ceiling is read from, restored on the way out."""

    def __init__(self, *, retained, head=8192, files=8):
        self.retained, self.head, self.files = retained, head, files

    def __enter__(self):
        self.previous = {name: os.environ.get(name) for name in
                         ("MP4_VIEW_PREFIX_BUDGET", "MP4_VIEW_MAX_FILES")}
        os.environ["MP4_VIEW_PREFIX_BUDGET"] = str(self.head)
        os.environ["MP4_VIEW_MAX_FILES"] = str(self.files)
        self.patcher = mock.patch.object(playback_view, "_MAX_RETAINED_BYTES", self.retained)
        self.patcher.start()
        return self

    def __exit__(self, *_exc):
        self.patcher.stop()
        for name, value in self.previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class Registry(unittest.TestCase):
    """The registry alone: claim, publish, retire, and the bytes each of them holds."""

    def setUp(self):
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        self.registry = playback_view._REGISTRY

    def retained(self) -> int:
        return playback_view.view_stats()["retained_bytes"]

    def decided(self, index: int, pieces: int, *, session: str = SESSION,
                head_len: int = 1024) -> playback_view.FileView:
        """One settled view, installed the way ``_decide`` installs it: claim, then publish."""
        layout = make_layout(pieces, head_len=head_len)
        view, we_claim = self.registry.claim(file_id(index), session)
        self.assertIsNotNone(view)
        self.assertTrue(we_claim, "a fresh file was not claimable")
        self.registry.publish(file_id(index), view, state="layout",
                              digest=f"{index:016x}", layout=layout, header=layout.header,
                              spans=len(layout._virt))
        return view


class TestWhatALayoutCosts(Registry):
    def test_the_piece_tables_are_measured_and_not_only_the_head(self):
        layout = make_layout(300_000)

        self.assertEqual(layout.arrays_bytes, 3 * 300_000 * 8,
                         "three 64-bit tables per piece are the layout's whole retained cost")

    def test_a_decided_view_is_charged_its_head_plus_its_tables(self):
        layout = make_layout(300_000)
        view = self.decided(0, 300_000)

        self.assertEqual(view.retained_bytes, len(layout.header) + layout.arrays_bytes)
        self.assertEqual(self.retained(), view.retained_bytes,
                         "the registry total ignored what the layout adds to its head")

    def test_a_declined_file_keeps_nothing_and_owes_nothing(self):
        with budget(retained=64 * 8192):
            view, _claimed = self.registry.claim(file_id(1), SESSION)
            self.assertEqual(view.reserved, playback_view.view_head_bytes(),
                             "an undecided claim already holds its head budget out of the ceiling")
            self.assertEqual(self.retained(), playback_view.view_head_bytes())

            self.registry.publish(file_id(1), view, state="none", reason="head-shape")

        self.assertEqual(view.retained_bytes, 0)
        self.assertEqual(self.retained(), 0, "a declined head stayed charged to the ceiling")

    def test_a_claim_that_is_given_back_leaves_no_reservation_behind(self):
        with budget(retained=4 * 8192):
            view, _claimed = self.registry.claim(file_id(2), SESSION)
            self.assertEqual(self.retained(), 8192)
            for _retry in range(4):
                self.registry.release(file_id(2), view)

            self.assertNotIn(file_id(2), self.registry._views)
            self.assertEqual(self.retained(), 0,
                             "a retired claim still held head bytes it no longer owns")


class TestTheCeilingHolds(Registry):
    def test_the_head_budget_is_spent_before_a_byte_is_read(self):
        with budget(retained=3 * 8192):
            for index in range(3):
                self.registry.claim(file_id(index), SESSION)
            self.assertEqual(self.retained(), 3 * 8192,
                             "three pending claims cost the process nothing on the books")

            fourth, claimed = self.registry.claim(file_id(9), SESSION)

            self.assertIsNotNone(fourth)
            self.assertTrue(claimed)
            self.assertLessEqual(self.retained(), 3 * 8192)
            self.assertNotIn(file_id(0), self.registry._views,
                             "room was made by forgetting a view somebody could still be served from")

    def test_the_file_view_cap_applies_to_a_claim_not_only_to_a_publish(self):
        with budget(retained=64 * 1024 * 1024, files=2):
            for index in range(2):
                self.registry.claim(file_id(index), SESSION)

            self.registry.claim(file_id(2), SESSION)

            self.assertEqual(playback_view.view_stats()["file_views"], 2)
            self.assertNotIn(file_id(0), self.registry._views)

    def test_a_bound_view_is_never_the_one_that_makes_room(self):
        with budget(retained=64 * 1024 * 1024, files=2), \
                mock.patch.object(playback_view._Registry, "_persist", return_value=True):
            held = self.decided(0, 64)
            self.registry.pin(playback_view._pin_key(SESSION, ref=file_id(0)[0],
                                                     file_key=file_id(0)[1], total=file_id(0)[2]),
                              held)
            self.registry.claim(file_id(1), SESSION)
            self.registry.claim(file_id(2), SESSION)

            self.assertIn(file_id(0), self.registry._views,
                          "an eviction moved a viewer that was still being served under this view")
            self.assertIs(self.registry.view(file_id(0)), held)
            self.assertLessEqual(self.retained(), 64 * 1024 * 1024)

    def test_only_bound_views_left_means_no_new_decision_rather_than_a_moved_viewer(self):
        with budget(retained=64 * 1024 * 1024, files=1), \
                mock.patch.object(playback_view._Registry, "_persist", return_value=True):
            held = self.decided(0, 64)
            self.registry.pin(playback_view._pin_key(SESSION, ref=file_id(0)[0],
                                                     file_key=file_id(0)[1], total=file_id(0)[2]),
                              held)

            view, claimed = self.registry.claim(file_id(7), SESSION)

            self.assertIsNone(view, "a new file was admitted by dropping a bound view")
            self.assertFalse(claimed)
            self.assertIs(self.registry.view(file_id(0)), held)

    def test_the_real_ceiling_is_a_bound_and_not_a_decoration(self):
        # The worst layout the module accepts: a head at the contract ceiling and the span ceiling in
        # piece tables.  Twelve of them cost more than 96 MiB, so it has to be the ceiling — and not
        # the file cap, set to 64 here — that decides how many the process keeps.
        cost = playback_view.CONTRACT_PREFIX_CEILING + 3 * 300_000 * 8
        with budget(retained=playback_view._MAX_RETAINED_BYTES,
                    head=playback_view.CONTRACT_PREFIX_CEILING, files=64):
            for index in range(12):
                self.decided(index, 300_000, head_len=playback_view.CONTRACT_PREFIX_CEILING)

            stats = playback_view.view_stats()
            held = list(self.registry._views.values())
            self.assertEqual(stats["retained_bytes"], cost * len(held),
                             "the figure the ceiling guards is not the memory the held views carry")
            self.assertLessEqual(stats["retained_bytes"], playback_view._MAX_RETAINED_BYTES,
                                 "the ceiling was advertised while the tables behind it went uncounted")
            self.assertLessEqual(stats["file_views"],
                                 playback_view._MAX_RETAINED_BYTES // cost + 1,
                                 "twelve worst-case layouts fit into a process that pays for nine")

    def test_parallel_claims_cannot_outrun_the_ceiling_between_them(self):
        with budget(retained=3 * 8192):
            barrier = threading.Barrier(8)

            def claim(index: int) -> None:
                barrier.wait(5.0)
                self.registry.claim(file_id(index), SESSION)

            threads = [threading.Thread(target=claim, args=(index,), daemon=True)
                       for index in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10.0)

            self.assertEqual([t for t in threads if t.is_alive()], [])
            self.assertLessEqual(self.retained(), 3 * 8192,
                                 "claims that raced each other admitted more head than the ceiling holds")


class TestBuildsAreBounded(unittest.IsolatedAsyncioTestCase):
    """Transient memory: a build is paid for by the ceiling only once it is a layout."""

    def setUp(self):
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)

    def free_slots(self) -> int:
        return playback_view._build_slots._value

    async def test_a_build_returns_its_slot_so_the_next_file_still_gets_one(self):
        layout = mp4_layout.Layout(header=b"z" * 16, file_size=4096)
        builder = mock.Mock(return_value=layout)
        before = self.free_slots()

        first, _reason = await playback_view._ask_builder(builder, b"z" * 16, 4096, "tg:a")
        second, _reason = await playback_view._ask_builder(builder, b"z" * 16, 4096, "tg:b")

        self.assertIs(first, layout)
        self.assertIs(second, layout)
        self.assertEqual(self.free_slots(), before, "a finished build kept a slot out of the process")

    async def test_a_failed_build_returns_its_slot_too(self):
        before = self.free_slots()

        layout, reason = await playback_view._ask_builder(
            mock.Mock(side_effect=RuntimeError("parser gave up")), b"z" * 16, 4096, "tg:a")

        self.assertIsNone(layout)
        self.assertEqual(reason, "layout-error")
        self.assertEqual(self.free_slots(), before)

    async def test_a_full_slot_defers_this_file_without_judging_it(self):
        held = [playback_view._build_slots.acquire(blocking=False)
                for _ in range(playback_view.MAX_BUILDS)]
        self.assertTrue(all(held), "the build slots are not what this test bounds")
        self.addCleanup(lambda: [playback_view._build_slots.release() for _ in held])
        builder = mock.Mock(return_value=mp4_layout.Layout(header=b"z" * 16, file_size=4096))

        with mock.patch.object(playback_view, "decide_wait_seconds", return_value=0.0):
            layout, reason = await playback_view._ask_builder(builder, b"z" * 16, 4096, "tg:busy")

        self.assertIsNone(layout)
        self.assertEqual(reason, playback_view.BUILD_BUSY)
        builder.assert_not_called()

    async def test_a_deferred_build_leaves_the_file_undecided(self):
        with mock.patch.object(playback_view, "_build_slots", threading.BoundedSemaphore(0)), \
                mock.patch.object(playback_view, "decide_wait_seconds", return_value=0.0):
            outcome, layout, _start, reason = await playback_view._resolve_layout(
                builder=mock.Mock(return_value=None), buf=bytearray(b"z" * 16), status="ready",
                payload_start=16, total=4096, budget=16, ref="tg:busy", file_key="tg:file:busy",
                fetch=None, manager=None, stream_kwargs={})

        self.assertEqual((outcome, layout, reason), ("inconclusive", None, ""),
                         "a busy build was recorded as a verdict about the file itself")

    async def _rejected(self, reason: str) -> tuple:
        """``_resolve_layout`` for a head whose index lies behind the payload, refused under ``reason``."""
        with mock.patch.object(playback_view.tail_view, "tail_layout",
                               mock.AsyncMock(return_value=(None, 0, reason))):
            return await playback_view._resolve_layout(
                builder=mock.Mock(return_value=None), buf=bytearray(b"z" * 16), status="rejected",
                payload_start=16, total=4096, budget=16, ref="tg:tail", file_key="tg:file:tail",
                fetch=None, manager=None, stream_kwargs={})

    async def test_a_tail_read_that_did_not_finish_leaves_the_file_undecided(self):
        """The transient half of tjoin38: an unfinished tail read is not a verdict about the index.

        Publishing ``none`` for it would keep a viewable film out of the view for the life of the record,
        which is the error ``test_a_deferred_build_leaves_the_file_undecided`` exists for one line up.
        """
        for reason in playback_view._INCONCLUSIVE_TAIL:
            with self.subTest(reason=reason):
                outcome, layout, _start, named = await self._rejected(reason)
                self.assertEqual((outcome, layout, named), ("inconclusive", None, reason),
                                 f"a {reason} tail refusal was recorded as a verdict about the file")

    async def test_a_tail_refusal_that_names_the_index_stays_a_verdict(self):
        """The other half of the same list: what the read learned about the file is not re-tried."""
        for reason in ("tail-refused", "tail-budget", "tail-error", "tail-unverified",
                       "tail-head-drift"):
            with self.subTest(reason=reason):
                outcome, layout, _start, named = await self._rejected(reason)
                self.assertEqual((outcome, layout, named), ("layout", None, reason),
                                 f"a {reason} tail verdict was reopened instead of published")

    async def test_a_queued_build_decides_once_a_slot_frees_up(self):
        """The bound is a queue and not a refusal: waiting for a slot costs a moment, not the view."""
        layout = mp4_layout.Layout(header=b"z" * 16, file_size=4096)
        held = [playback_view._build_slots.acquire(blocking=False)
                for _ in range(playback_view.MAX_BUILDS)]
        self.assertTrue(all(held))
        builder = mock.Mock(return_value=layout)

        async def decide_behind_the_queue() -> tuple:
            waiter = asyncio.create_task(
                playback_view._ask_builder(builder, b"z" * 16, 4096, "tg:queued"))
            await asyncio.sleep(0.1)
            playback_view._build_slots.release()
            return await waiter

        try:
            built, reason = await asyncio.wait_for(decide_behind_the_queue(), timeout=5.0)
        finally:
            playback_view._build_slots.release()

        self.assertIs(built, layout, "a build that only had to wait was refused instead")
        self.assertEqual(reason, "")


if __name__ == "__main__":
    unittest.main()
