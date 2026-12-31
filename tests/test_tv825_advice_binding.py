"""Isolated tests for binding buffer advice to a playback session and film (plan825).

The defect: ``GET /api/v1/playback/capabilities`` asked the stream manager for advice with no
session and no item, and ``_advice_target()`` answered for whichever key had streamed last in
the whole process.  Two viewers of one account therefore received one another's reserve, and a
viewer that changed films was handed the advice computed for the film it had left.

Pinned here, with an injected governor, no database, no network, no Telegram and no media:

* the binding: an ask that names its session is answered for that session's film, and the three
  additive keys say which film the body describes and whether it is the caller's own;
* the film change: the answer moves with the session that changed, and a session that has opened
  no window borrows nobody else's film;
* stale advice: a caller cannot name a film of its own, a retired window keeps the binding it
  earned, and one viewer's held reserve is not reported to another;
* low memory: the pressure clamp still answers for the asking session's film;
* fallback: an unbound ask returns the 0.8.24 body verbatim plus the additive keys, and the
  governor-only fallback publishes the same keys as unbound.
"""

from __future__ import annotations

import inspect
import os
import unittest
from unittest.mock import MagicMock, patch

from starlette.testclient import TestClient

from resolver.playback_advice_scope import (
    PLAYBACK_SESSION_HEADER,
    advice_session,
    unbound_advice_fields,
)
from resolver.telegram_stream import ParallelTelegramStreamManager, StreamBufferPlan

ENV_FLAG = "PLAYBACK_BUFFER_HYSTERESIS_ENABLED"

# The 16 keys the answer carried in 0.8.24, in order, frozen as the compatibility contract.
LEGACY_KEYS = (
    "recommended_profile", "target_buffer_seconds", "min_buffer_ms", "max_buffer_ms",
    "rebuffer_ms", "parallel_downloads", "reason", "memory_pressure",
    "ewma_throughput_mbps", "cancelled_post_seek_jobs", "cancelled_post_seek_bytes",
    "desired_buffer_seconds", "reserve_held", "reserve_transitions",
    "reserve_for_active_item", "abandoned_cancel_bytes",
)
BINDING_KEYS = ("advice_scope", "advice_bound", "advice_item_id")
# The reserve pilot answers a different question (how many films the process holds), so it
# publishes under its own names.  Pinned here too: an integration must not grow the payload
# silently, and a released client only ever reads the 16 legacy keys above.
RESERVE_KEYS = ("reserve_scope", "reserve_live_items", "reserve_item_diagnostics", "reserve_budget")

SESSION_ONE = "tvsession00000000000001"
SESSION_TWO = "tvsession00000000000002"
# p50 bitrate of the real 72 h playback population, the shape the deep plan is sized for.
SLOW_BITRATE = 2_420_000
FAST_BITRATE = 10_000_000
FAST_THROUGHPUT = 40_000_000.0
DEEP_KEY = "tg:-1001:11:docDeep"
TIGHT_KEY = "tg:-1001:12:docTight"


class _StubGovernor:
    def __init__(self, mem_util: float | None = 0.25) -> None:
        self.mem_util = mem_util
        self.settings = None

    def snapshot(self) -> dict:
        return {"enabled": True, "level": 0, "memory_utilization": self.mem_util}

    def background_limit(self, base: int) -> int:
        return base


def _manager(governor: _StubGovernor | None = None) -> ParallelTelegramStreamManager:
    return ParallelTelegramStreamManager(
        workers=4, global_workers=6, block_size=524_288,
        read_ahead_bytes=32 * 1024 * 1024, max_cache_bytes=64 * 1024 * 1024,
        resource_governor=governor if governor is not None else _StubGovernor(),
    )


class _Token:
    """Stand-in for the reader handle the transfer path registers a window under."""

    def __init__(self) -> None:
        self.superseded = False


async def _open(mgr, key: str, session: str, *, background: bool = False) -> _Token:
    """Record a live window the way the transfer path does, and return its consumer token."""
    token = _Token()
    plan = StreamBufferPlan(20.0, 8, mgr.workers, "test")
    await mgr._register_active_stream(
        key, key, plan, token, {}, 0, 200, background, session,
    )
    return token


async def _seek(mgr, key: str, session: str, *, start_block: int) -> _Token:
    """Re-register the same session's window at a new position, as a seek does.

    A seek moves ``start_block`` but keeps the film key and the playback session, so the
    transfer path runs the supersession pass (retiring windows left behind) and then re-notes
    the very same binding.  The advice must stay bound to that film across the jump.
    """
    token = _Token()
    plan = StreamBufferPlan(20.0, 8, mgr.workers, "test")
    await mgr._register_active_stream(
        key, key, plan, token, {}, start_block, start_block + 200, False, session,
    )
    return token


class AdviceBindingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._env = patch.dict(os.environ, {ENV_FLAG: "0"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.mgr = _manager()

    def _give_two_viewers_one_film_each(self) -> None:
        """One account, two sessions, two films with opposite link evidence."""
        self.mgr._key_bitrate_bps[DEEP_KEY] = SLOW_BITRATE
        self.mgr._key_instability[DEEP_KEY] = 1.0
        self.mgr._key_bitrate_bps[TIGHT_KEY] = FAST_BITRATE
        self.mgr._key_throughput_bps[TIGHT_KEY] = FAST_THROUGHPUT
        self.mgr._key_instability[TIGHT_KEY] = 0.0

    async def test_a_bound_ask_answers_for_the_film_that_asked(self) -> None:
        self._give_two_viewers_one_film_each()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        await _open(self.mgr, TIGHT_KEY, SESSION_TWO)

        deep = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        tight = self.mgr.get_adaptive_advice(playback_session_id=SESSION_TWO)

        self.assertEqual(deep["advice_scope"], "session")
        self.assertTrue(deep["advice_bound"])
        self.assertEqual(deep["advice_item_id"], DEEP_KEY)
        self.assertEqual((tight["advice_scope"], tight["advice_item_id"]), ("session", TIGHT_KEY))

        self.assertEqual((deep["recommended_profile"], deep["target_buffer_seconds"]),
                         ("large", 40.0))
        self.assertEqual((tight["recommended_profile"], tight["target_buffer_seconds"]),
                         ("fast_start", 12.0))
        self.assertNotEqual(deep["target_buffer_seconds"], tight["target_buffer_seconds"],
                            "two viewers of one account must not share a reserve")
        self.assertTrue(deep["reserve_for_active_item"])
        self.assertTrue(tight["reserve_for_active_item"])

    async def test_the_unbound_ask_is_the_old_answer_plus_the_binding_keys(self) -> None:
        self._give_two_viewers_one_film_each()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)

        advice = self.mgr.get_adaptive_advice()

        self.assertEqual(tuple(advice), LEGACY_KEYS + BINDING_KEYS + RESERVE_KEYS)
        # A fallback answer describes the process, so it says it is nobody's film and names no
        # stream key: a 0.8.24 client could not read one, and a 0.8.25 client must not either.
        self.assertEqual(advice["advice_scope"], "global")
        self.assertFalse(advice["advice_bound"])
        self.assertIsNone(advice["advice_item_id"])
        self.assertEqual(
            {k: v for k, v in advice.items() if k in LEGACY_KEYS},
            {
                "recommended_profile": "large", "target_buffer_seconds": 40.0,
                "min_buffer_ms": 12_000, "max_buffer_ms": 60_000, "rebuffer_ms": 3_500,
                "parallel_downloads": 4, "reason": "unstable_link", "memory_pressure": 0.25,
                "ewma_throughput_mbps": None, "cancelled_post_seek_jobs": 0,
                "cancelled_post_seek_bytes": 0, "desired_buffer_seconds": 40.0,
                "reserve_held": False, "reserve_transitions": 0,
                "reserve_for_active_item": True, "abandoned_cancel_bytes": 0,
            },
            "0.8.24 clients must read identical values",
        )

    async def test_a_fresh_manager_still_answers_the_default_plan(self) -> None:
        advice = self.mgr.get_adaptive_advice()
        self.assertEqual(advice["advice_scope"], "global")
        self.assertFalse(advice["advice_bound"])
        self.assertIsNone(advice["advice_item_id"])
        self.assertEqual(advice["recommended_profile"], "standard")
        self.assertEqual(advice["target_buffer_seconds"], 16.0)
        self.assertEqual(advice["reason"], "default")

    async def test_changing_film_moves_the_answer_with_the_session(self) -> None:
        self._give_two_viewers_one_film_each()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        self.assertEqual(
            self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)["advice_item_id"],
            DEEP_KEY,
        )

        await _open(self.mgr, TIGHT_KEY, SESSION_ONE)
        moved = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        self.assertEqual(moved["advice_item_id"], TIGHT_KEY)
        self.assertEqual(moved["recommended_profile"], "fast_start")
        self.assertEqual(moved["advice_scope"], "session")
        # The other viewer keeps its own film and its own reserve.
        await _open(self.mgr, DEEP_KEY, SESSION_TWO)
        self.assertEqual(
            self.mgr.get_adaptive_advice(playback_session_id=SESSION_TWO)["advice_item_id"],
            DEEP_KEY,
        )
        self.assertEqual(len(self.mgr._session_items), 2)

    async def test_an_unknown_session_borrows_nobody_s_film(self) -> None:
        self._give_two_viewers_one_film_each()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)

        # A player asking before its first Range: no window yet, so nothing to bind to.
        cold = self.mgr.get_adaptive_advice(playback_session_id=SESSION_TWO)
        self.assertEqual(cold["advice_scope"], "global")
        self.assertFalse(cold["advice_bound"])
        self.assertIsNone(cold["advice_item_id"])
        self.assertEqual(cold["target_buffer_seconds"], 16.0)
        self.assertFalse(cold["reserve_for_active_item"],
                         "the answer must not claim another session is on screen")

    async def test_the_film_is_server_evidence_and_never_a_client_claim(self) -> None:
        self._give_two_viewers_one_film_each()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)

        # A stream key is the manager's own vocabulary.  Accepting one from a caller would let
        # it ask whether another viewer is streaming a given document, and would grow the
        # per-file maps one entry per ask, so the advice route cannot name a film at all.
        with self.assertRaises(TypeError):
            self.mgr.get_adaptive_advice(item_id=TIGHT_KEY)
        self.assertEqual(
            sorted(inspect.signature(self.mgr.get_adaptive_advice).parameters),
            ["bitrate_bps", "playback_session_id"],
        )
        self.assertNotIn("7c1f-video-42", self.mgr._key_bitrate_bps)

    async def test_low_memory_clamps_the_size_but_not_the_binding(self) -> None:
        mgr = _manager(_StubGovernor(mem_util=0.92))
        mgr._key_bitrate_bps[DEEP_KEY] = SLOW_BITRATE
        mgr._key_instability[DEEP_KEY] = 1.0
        await _open(mgr, DEEP_KEY, SESSION_ONE)

        advice = mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        self.assertEqual(advice["recommended_profile"], "low_memory")
        self.assertEqual(advice["target_buffer_seconds"], 8.0)
        self.assertEqual(
            (advice["min_buffer_ms"], advice["max_buffer_ms"], advice["rebuffer_ms"]),
            (5_000, 15_000, 2_500),
        )
        self.assertEqual(advice["reason"], "memory_pressure")
        self.assertEqual(advice["memory_pressure"], 0.92)
        self.assertTrue(advice["advice_bound"])
        self.assertEqual(advice["advice_item_id"], DEEP_KEY)

    async def test_a_retired_window_keeps_the_binding_it_earned(self) -> None:
        self._give_two_viewers_one_film_each()
        token = await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        await self.mgr._unregister_active_stream(DEEP_KEY, DEEP_KEY, token, False, SESSION_ONE)

        # The next ask lands between the reader stopping and the new window opening; the
        # binding stays so the advice does not fall back to a stranger's film mid-seek.
        advice = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        self.assertEqual(advice["advice_item_id"], DEEP_KEY)
        self.assertEqual(advice["advice_scope"], "session")
        self.assertTrue(advice["advice_bound"])
        self.assertFalse(advice["reserve_for_active_item"],
                         "no window is live, so nothing is claimed as on screen")

    async def test_a_seek_within_a_film_keeps_its_binding(self) -> None:
        self._give_two_viewers_one_film_each()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        await _open(self.mgr, TIGHT_KEY, SESSION_TWO)
        before = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)

        await _seek(self.mgr, DEEP_KEY, SESSION_ONE, start_block=120)
        after = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)

        # The jump is inside the same film: the answer must not drift to a stranger's reserve.
        self.assertEqual(after["advice_scope"], "session")
        self.assertTrue(after["advice_bound"])
        self.assertEqual(after["advice_item_id"], DEEP_KEY)
        self.assertEqual(after["recommended_profile"], before["recommended_profile"])
        # One film per session: the seek re-notes the same key, so the map neither grows nor
        # loses it, and the other viewer keeps its own film untouched.
        self.assertEqual(self.mgr._session_items.get(SESSION_ONE), DEEP_KEY)
        self.assertEqual(len(self.mgr._session_items), 2)
        self.assertEqual(
            self.mgr.get_adaptive_advice(playback_session_id=SESSION_TWO)["advice_item_id"],
            TIGHT_KEY,
        )

    async def test_a_seek_onto_a_new_film_rebinds_to_the_new_film(self) -> None:
        self._give_two_viewers_one_film_each()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)

        # A "seek" whose target resolves to a different document is really a film change under
        # the same session; the last opening wins, not the stale first binding.
        await _seek(self.mgr, TIGHT_KEY, SESSION_ONE, start_block=40)
        advice = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        self.assertEqual(advice["advice_item_id"], TIGHT_KEY)
        self.assertEqual(advice["recommended_profile"], "fast_start")
        self.assertEqual(self.mgr._session_items.get(SESSION_ONE), TIGHT_KEY)
        self.assertEqual(len(self.mgr._session_items), 1)

    async def test_one_viewer_s_held_reserve_is_not_reported_for_another(self) -> None:
        os.environ[ENV_FLAG] = "1"
        self.mgr = _manager()  # the switch is read when the reserve is built
        self._give_two_viewers_one_film_each()
        await _open(self.mgr, DEEP_KEY, SESSION_ONE)
        await _open(self.mgr, TIGHT_KEY, SESSION_TWO)

        self.assertEqual(
            self.mgr.committed_stream_buffer_plan(key=DEEP_KEY, bitrate_bps=SLOW_BITRATE)
            .read_ahead_blocks, 24,
        )
        # The link settles: the ask drops, the committed reserve holds through the dwell.
        self.mgr._key_instability[DEEP_KEY] = 0.0
        self.mgr._key_throughput_bps[DEEP_KEY] = FAST_THROUGHPUT
        held = self.mgr.committed_stream_buffer_plan(key=DEEP_KEY, bitrate_bps=SLOW_BITRATE)
        self.assertTrue(held.reason.endswith("+held"))
        self.assertIsNone(self.mgr._reserve.diagnostics(TIGHT_KEY)["committed"],
                          "film B owns no history of its own to hold onto")

        asked = self.mgr.get_adaptive_advice(playback_session_id=SESSION_ONE)
        other = self.mgr.get_adaptive_advice(playback_session_id=SESSION_TWO)
        self.assertTrue(asked["reserve_held"])
        self.assertEqual(asked["target_buffer_seconds"], 40.0)
        self.assertEqual(asked["desired_buffer_seconds"], 12.0)
        self.assertFalse(other["reserve_held"])
        self.assertEqual(other["target_buffer_seconds"], 12.0)
        self.assertEqual(self.mgr._reserve.diagnostics(DEEP_KEY)["committed_blocks"], 24)

    async def test_the_binding_map_stays_bounded_across_many_sessions(self) -> None:
        for index in range(200):
            key = f"tg:-1001:{index}:doc"
            self.mgr._key_bitrate_bps[key] = SLOW_BITRATE
            await _open(self.mgr, key, f"tvsession0000000000{index:04d}")
        self.assertLessEqual(len(self.mgr._session_items), 64)
        newest = self.mgr.get_adaptive_advice(playback_session_id="tvsession00000000000199")
        self.assertEqual(newest["advice_item_id"], "tg:-1001:199:doc")


class AdviceSessionHeaderTest(unittest.TestCase):
    def test_the_name_is_read_verbatim(self) -> None:
        self.assertEqual(advice_session({PLAYBACK_SESSION_HEADER: SESSION_ONE}), SESSION_ONE)

    def test_a_client_that_names_nothing_is_unbound(self) -> None:
        self.assertIsNone(advice_session({}))

    def test_an_unrecognised_shape_is_dropped_not_sanitised(self) -> None:
        for session in ("short", "x" * 65, "tv session", "tv/session", "tv:session", "", "  "):
            self.assertIsNone(advice_session({PLAYBACK_SESSION_HEADER: session}), session)

    def test_the_fallback_publishes_the_same_three_keys(self) -> None:
        self.assertEqual(tuple(unbound_advice_fields()), BINDING_KEYS)
        self.assertEqual(
            unbound_advice_fields(),
            {"advice_scope": "global", "advice_bound": False, "advice_item_id": None},
        )


class _RecordingManager:
    def __init__(self) -> None:
        self.seen: list[dict] = []

    def get_adaptive_advice(self, **kwargs) -> dict:
        self.seen.append(kwargs)
        return {**dict.fromkeys(LEGACY_KEYS, "x"), **unbound_advice_fields()}


class CapabilitiesRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        from resolver.desktop_api import create_desktop_integration_app

        self.recorder = _RecordingManager()
        for target in (
            patch("resolver.desktop_api._db_connection", return_value=MagicMock()),
            patch("resolver.desktop_api._verify_client_session", return_value=None),
            patch("resolver.providers.telegram_download._global_stream_manager", self.recorder),
        ):
            target.start()
            self.addCleanup(target.stop)
        self.client = TestClient(create_desktop_integration_app())
        self.auth = {"Authorization": "Bearer ah_tok_test_dummy"}

    def _ask(self, headers: dict[str, str]):
        return self.client.get("/api/v1/playback/capabilities", headers={**self.auth, **headers})

    def test_the_route_hands_the_manager_the_session_it_was_given(self) -> None:
        res = self._ask({PLAYBACK_SESSION_HEADER: SESSION_ONE})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("cache-control"), "private, no-store")
        self.assertEqual(self.recorder.seen, [{"playback_session_id": SESSION_ONE}])
        self.assertEqual(
            tuple(k for k in res.json()["adaptive_buffering"] if k in BINDING_KEYS),
            BINDING_KEYS,
        )

    def test_an_old_client_is_still_answered_for(self) -> None:
        res = self._ask({})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.recorder.seen, [{"playback_session_id": None}])

    def test_a_malformed_session_never_reaches_the_manager(self) -> None:
        res = self._ask({PLAYBACK_SESSION_HEADER: "tg:1:2:doc"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.recorder.seen, [{"playback_session_id": None}])

    def test_the_query_parameter_contract_is_untouched(self) -> None:
        self._ask({PLAYBACK_SESSION_HEADER: SESSION_ONE})
        res = self.client.get(
            "/api/v1/playback/capabilities?foo=bar",
            headers={**self.auth, PLAYBACK_SESSION_HEADER: SESSION_ONE},
        )
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.headers.get("cache-control"), "private, no-store")
        self.assertEqual(len(self.recorder.seen), 1, "a rejected ask must not consult the manager")

    def test_the_governor_fallback_declares_itself_unbound(self) -> None:
        with patch("resolver.providers.telegram_download._global_stream_manager", None):
            res = self._ask({PLAYBACK_SESSION_HEADER: SESSION_ONE})
        self.assertEqual(res.status_code, 200)
        body = res.json()["adaptive_buffering"]
        self.assertEqual(body["advice_scope"], "global")
        self.assertFalse(body["advice_bound"])
        self.assertIsNone(body["advice_item_id"])
        # road31 T2: the fallback also publishes the byte/time geometry it can stand behind, so the
        # answer is one consistent document -- 8 governor fields, 3 binding keys, 2 geometry units.
        self.assertEqual(len(body), 13, "8 governor fields plus the 3 binding keys plus the 2 units")
        self.assertIn("block_bytes", body)
        self.assertIn("cache_idle_ttl_seconds", body)


if __name__ == "__main__":
    unittest.main()
