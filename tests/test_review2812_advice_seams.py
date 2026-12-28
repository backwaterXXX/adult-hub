"""Regression tests for the seams that merge.patch (0708205c + adaptive/priority/tv) welded shut.

Each case pins a risk the night integration could have reintroduced, and runs with the
hysteresis switch ON -- the pre-merge binding suite answers with the switch off, so the
committed reserve and the session binding were never exercised together:

* two viewers, two films: each bound answer describes its own film, and the reserve liveness
  vocabulary says "global, two live items" instead of claiming one film;
* a poll for a session that never opened a window costs the reserve nothing (no registry slot,
  no committed state) -- the adaptive "observation must not create state" gate at the merged seam;
* a film change under one session drops the old film's id from the answer at once;
* a session whose entry left the bounded binding map is still answered for its own film, or
  unbound -- never for somebody else's;
* a superseded (cancelled) window keeps the binding it earned while the reserve holds it.

No database, no network, no Telegram, no media: an injected governor and the transfer path's own
registration calls.
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from resolver.telegram_stream import ParallelTelegramStreamManager, StreamBufferPlan

ENV_FLAG = "PLAYBACK_BUFFER_HYSTERESIS_ENABLED"

SESSION_ONE = "tvsession00000000000001"
SESSION_TWO = "tvsession00000000000002"
SESSION_STRANGER = "tvsession00000000000099"
DEEP_KEY = "tg:-1001:11:docDeep"
TIGHT_KEY = "tg:-1001:12:docTight"
LATER_KEY = "tg:-1001:13:docLater"
SLOW_BITRATE = 2_420_000
FAST_BITRATE = 10_000_000


class _StubGovernor:
    def __init__(self, mem_util: float | None = 0.25) -> None:
        self.mem_util = mem_util
        self.settings = None

    def snapshot(self) -> dict:
        return {"enabled": True, "level": 0, "memory_utilization": self.mem_util}

    def background_limit(self, base: int) -> int:
        return base


def _manager() -> ParallelTelegramStreamManager:
    return ParallelTelegramStreamManager(
        workers=4, global_workers=6, block_size=524_288,
        read_ahead_bytes=32 * 1024 * 1024, max_cache_bytes=64 * 1024 * 1024,
        resource_governor=_StubGovernor(),
    )


class _Token:
    def __init__(self) -> None:
        self.superseded = False


async def _open(mgr, key: str, session: str, *, start_block: int = 0) -> _Token:
    token = _Token()
    plan = StreamBufferPlan(20.0, 8, mgr.workers, "test")
    await mgr._register_active_stream(
        key, key, plan, token, {}, start_block, start_block + 200, False, session,
    )
    return token


class MergedSeamTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {ENV_FLAG: "1"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.mgr = _manager()

    def _two_films(self) -> None:
        self.mgr._key_bitrate_bps[DEEP_KEY] = SLOW_BITRATE
        self.mgr._key_instability[DEEP_KEY] = 1.0
        self.mgr._key_bitrate_bps[TIGHT_KEY] = FAST_BITRATE
        self.mgr._key_instability[TIGHT_KEY] = 0.0

    async def test_two_viewers_share_neither_reserve_nor_liveness_word(self) -> None:
        self._two_films()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        await _open(self.mgr, TIGHT_KEY, SESSION_TWO)

        deep = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        tight = self.mgr.get_adaptive_advice(playback_session_id=SESSION_TWO)

        self.assertEqual((deep["advice_scope"], deep["advice_item_id"]), ("session", DEEP_KEY))
        self.assertEqual((tight["advice_scope"], tight["advice_item_id"]), ("session", TIGHT_KEY))
        self.assertEqual(deep["reserve_scope"], "global")
        self.assertEqual(deep["reserve_live_items"], 2)
        self.assertEqual(tight["reserve_live_items"], 2)
        for label, advice, own in (("deep", deep, DEEP_KEY), ("tight", tight, TIGHT_KEY)):
            self.assertEqual(advice["advice_item_id"], own, f"{label} names its own film")
            self.assertNotEqual(advice["target_buffer_seconds"],
                                (tight if own == DEEP_KEY else deep)["target_buffer_seconds"],
                                f"{label} is sized for its own film")

    async def test_a_poll_for_an_unknown_session_costs_the_reserve_nothing(self) -> None:
        self._two_films()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        keys_before = len(self.mgr._reserve._by_key)
        tracked_before = self.mgr._reserve_budget()["tracked_keys"]

        stranger = self.mgr.get_adaptive_advice(playback_session_id=SESSION_STRANGER)

        self.assertEqual(stranger["advice_scope"], "global")
        self.assertFalse(stranger["advice_bound"])
        self.assertIsNone(stranger["advice_item_id"])
        self.assertEqual(len(self.mgr._reserve._by_key), keys_before,
                         "an unknown session must not spend a slot of the bounded registry")
        self.assertEqual(self.mgr._reserve_budget()["tracked_keys"], tracked_before)
        self.assertIsNone(stranger["reserve_item_diagnostics"]["committed"])

    async def test_a_film_change_under_one_session_drops_the_old_film(self) -> None:
        self._two_films()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        before = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        await _open(self.mgr, TIGHT_KEY, SESSION_ONE)
        after = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)

        self.assertEqual(before["advice_item_id"], DEEP_KEY)
        self.assertEqual(after["advice_item_id"], TIGHT_KEY)
        self.assertEqual(after["advice_scope"], "session")
        self.assertTrue(after["advice_bound"])

    async def test_a_session_evicted_from_the_binding_map_is_not_answered_for_another(self) -> None:
        self._two_films()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        for index in range(70):
            await _open(self.mgr, TIGHT_KEY, f"tvfiller{index:06d}xxxxx")
        self.assertNotIn(SESSION_ONE, self.mgr._session_items,
                         "the fixture must actually pass the bounded map limit of 64")

        moved = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)

        self.assertIn(moved["advice_scope"], ("session", "global"))
        if moved["advice_bound"]:
            self.assertEqual(moved["advice_item_id"], DEEP_KEY,
                             "a session the transfer path still has a window for must be re-found, "
                             "and it must never be answered with somebody else's film")

    async def test_a_superseded_window_keeps_the_binding_while_the_reserve_holds(self) -> None:
        self._two_films()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        bound = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        await _open(self.mgr, DEEP_KEY, SESSION_ONE, start_block=400)

        after = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)

        self.assertEqual((after["advice_scope"], after["advice_item_id"]),
                         (bound["advice_scope"], bound["advice_item_id"]))
        self.assertEqual(after["reserve_scope"], "item")
        self.assertEqual(after["reserve_live_items"], 1)
        self.assertTrue(after["reserve_for_active_item"])


if __name__ == "__main__":
    unittest.main()
