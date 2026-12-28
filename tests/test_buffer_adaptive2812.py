"""ADAPTIVE2812: is the committed reserve ready to be switched on, and provably switchable off?

``tests/test_buffer825_activation.py`` proved the *rules* (consent, churn, memory, seeks, old
clients).  This file covers what that report left open for the pilot, on the released 0.8.24 tree:

1. propagation -- the flag has to survive compose -> container env -> stream manager in every
   stack the operator can deploy, and the dwell it claims to reuse has to come from there;
2. activation proof -- after a restart the operator must be able to *read* that the switch took
   effect, with no viewer playing and without minting a session to find out;
3. RAM -- the window the reserve holds is bytes, and the number a pilot can stop on is the total
   across films measured against the ring buffer, at the values the shipped compose sets;
4. bad and stale data -- nonsense signals, a viewing count nobody decremented: none may push the
   advice outside the contract released clients read;
5. withdrawal -- once the flag is back to ``false`` and the process restarted, nothing may still
   look like an experiment: no committed blocks, no transitions, no held window.

Deterministic stubs only: injected clock, no network, no database, no media, no provider, no
timers.  Nothing here activates anything and no repository file is written.
"""

from __future__ import annotations

import os
import re
import unittest
from itertools import cycle, islice
from pathlib import Path
from unittest.mock import patch

from resolver.buffer_hysteresis import (
    DEFAULT_RETIRE_DWELL_SECONDS,
    ENV_FLAG,
    ReserveHysteresis,
    hysteresis_enabled,
)
from resolver.telegram_stream import ParallelTelegramStreamManager

from tests.test_buffer_plan15_reserve_hysteresis import (
    FLAPPING_LINK,
    REAL_MEDIAN_BITRATE,
    SAMPLE_INTERVAL_S,
    _flips,
    _GovernorSettings,
    _MockGovernor,
)
from tests.compose_loader import load_compose

ROOT = Path(__file__).resolve().parents[1]
DEPLOYABLE_COMPOSE = (
    "docker-compose.yml",
    "compose.standalone.yml",
    "release/standalone/docker-compose.yml",
)
COMPOSE_FILES = DEPLOYABLE_COMPOSE + ("docker-compose.dev.yml",)
ENV_EXAMPLES = (".env.example", "release/standalone/.env.example")
##: The whole additive surface on top of the released 16 advice keys: three bind the answer to
##: the asking session (TV contract), four describe the process-wide reserve (this pilot).
PILOT_ADVICE_KEYS = frozenset({
    "advice_bound", "advice_item_id", "advice_scope",
    "reserve_budget", "reserve_item_diagnostics", "reserve_live_items", "reserve_scope",
})
RAM_KEYS = ("TELEGRAM_READ_AHEAD_BYTES", "TELEGRAM_STREAM_CACHE_BYTES", "TELEGRAM_DOWNLOAD_BLOCK_BYTES")
#: Defaults the resolver falls back to when a stack injects nothing (telegram_download.py).
CODE_RAM_DEFAULTS = {
    "TELEGRAM_READ_AHEAD_BYTES": 33554432,
    "TELEGRAM_STREAM_CACHE_BYTES": 134217728,
    "TELEGRAM_DOWNLOAD_BLOCK_BYTES": 524288,
}
ONE_HOUR_SAMPLES = int(3600 // SAMPLE_INTERVAL_S)
PROFILES = frozenset({"low_memory", "large", "standard", "fast_start"})
OTHER = "tg:chan:2:doc:245760"
INTERPOLATION = re.compile(r"^\$\{([A-Z0-9_]+):-?(.*)\}$")
_INT_ENV = re.compile(r'_int_env\(\s*"(TELEGRAM_[A-Z_]+)"\s*,\s*(\d+)\s*\)')


def _resolver_env(compose_name: str) -> dict[str, str]:
    environment = load_compose(ROOT / compose_name)["services"]["resolver"]["environment"]
    if isinstance(environment, dict):
        return {str(k): "" if v is None else str(v) for k, v in environment.items()}
    mapping: dict[str, str] = {}
    for item in environment:
        name, _, value = str(item).partition("=")
        mapping[name] = value
    return mapping


def _injected_default(compose_name: str, key: str) -> str | None:
    """What a stack hands the container when the operator set nothing; None when it does not ask."""
    env = _resolver_env(compose_name)
    if key not in env:
        return None
    raw = env[key].strip()
    match = INTERPOLATION.match(raw)
    if match:
        assert match.group(1) == key, f"{compose_name}: {key} interpolates {match.group(1)}"
        return match.group(2)
    return raw


def _effective(key: str, compose_name: str = "docker-compose.yml") -> int:
    raw = _injected_default(compose_name, key)
    return CODE_RAM_DEFAULTS[key] if raw is None else int(raw)


def _env_example_value(name: str, key: str) -> str | None:
    for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            continue
        var, sep, value = stripped.partition("=")
        if sep and var.strip() == key:
            return value.strip()
    return None


class _Harness(unittest.TestCase):
    """Manager assembled with the numbers ``telegram_download`` would feed it."""

    def setUp(self) -> None:
        self.governor = _MockGovernor(mem_util=0.25, level=0)

    def _mgr(self, *, from_compose: bool = False, **overrides) -> ParallelTelegramStreamManager:
        cfg = {
            "workers": 4, "global_workers": 6, "block_size": 524288,
            "read_ahead_bytes": 67108864, "max_cache_bytes": 268435456,
            "resource_governor": self.governor,
        }
        if from_compose:
            cfg["block_size"] = _effective("TELEGRAM_DOWNLOAD_BLOCK_BYTES")
            cfg["read_ahead_bytes"] = _effective("TELEGRAM_READ_AHEAD_BYTES")
            cfg["max_cache_bytes"] = _effective("TELEGRAM_STREAM_CACHE_BYTES")
        cfg.update(overrides)
        return ParallelTelegramStreamManager(**cfg)

    def _clocked(self, mgr) -> list:
        now = [1000.0]
        mgr._reserve._clock = lambda: now[0]
        return list(islice(cycle(FLAPPING_LINK), ONE_HOUR_SAMPLES)), now

    def _small(self, **overrides) -> ParallelTelegramStreamManager:
        """The sizing the hysteresis rules were proved on: 64 blocks of 512 KiB in a 64 MiB ring."""
        cfg = {"block_size": 524288, "read_ahead_bytes": 32 * 1048576, "max_cache_bytes": 64 * 1048576}
        cfg.update(overrides)
        return self._mgr(**cfg)

    def _tiny(self, **overrides) -> ParallelTelegramStreamManager:
        """Kibibyte arithmetic, so a byte-count assertion cannot be satisfied by rounding."""
        cfg = {"block_size": 1024, "read_ahead_bytes": 16 * 1024, "max_cache_bytes": 64 * 1024}
        cfg.update(overrides)
        return self._mgr(**cfg)


class PropagationTest(_Harness):
    """1. Every deployable stack carries the switch, and the carried value is understood."""

    def test_every_stack_exposes_the_switch_to_the_resolver_defaulting_off(self) -> None:
        for name in COMPOSE_FILES:
            with self.subTest(compose=name):
                self.assertIn(ENV_FLAG, _resolver_env(name), f"{name}: no switch to set for a pilot")
                self.assertEqual(_injected_default(name, ENV_FLAG).lower(), "false",
                                 f"{name}: the shipped default must be off")

    def test_no_example_environment_enables_the_pilot(self) -> None:
        for name in ENV_EXAMPLES:
            with self.subTest(env_example=name):
                self.assertEqual(_env_example_value(name, ENV_FLAG), "false",
                                 f"{name}: the shipped example must say false")

    def test_the_value_compose_injects_is_a_value_the_parser_understands(self) -> None:
        """A stack injecting e.g. ``off`` while the parser wanted ``no`` would silently no-op."""
        for name in COMPOSE_FILES:
            with patch.dict(os.environ, {ENV_FLAG: _injected_default(name, ENV_FLAG)}, clear=True), \
                    self.subTest(compose=name):
                self.assertFalse(self._mgr()._reserve.enabled, f"{name} injects a non-off value")
        with patch.dict(os.environ, {ENV_FLAG: "true"}):
            self.assertTrue(hysteresis_enabled())

    def test_the_ram_knobs_the_ceiling_is_made_of_are_positive_byte_counts(self) -> None:
        for name in COMPOSE_FILES:
            for key in RAM_KEYS:
                raw = _injected_default(name, key)
                if raw is None:
                    continue  # the stack falls back to the resolver default, pinned below
                with self.subTest(compose=name, key=key):
                    self.assertRegex(raw, r"^\d+$", f"{name}: {key}={raw!r} is not a byte count")
                    self.assertGreater(int(raw), 0, key)

    def test_the_resolver_fallbacks_and_the_compose_values_agree_where_both_exist(self) -> None:
        """Compose always wins at runtime; the fallback only matters for a stack that omits a key."""
        source = (ROOT / "resolver" / "providers" / "telegram_download.py").read_text(encoding="utf-8")
        found = dict(_INT_ENV.findall(source))
        self.assertEqual(
            {key: int(found[key]) for key in CODE_RAM_DEFAULTS if key in found},
            {k: v for k, v in CODE_RAM_DEFAULTS.items() if k in found},
        )
        for key in RAM_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, found, f"{key} no longer reaches the manager from the environment")
                for name in DEPLOYABLE_COMPOSE:
                    raw = _injected_default(name, key)
                    if raw is not None:
                        self.assertGreater(int(raw), 0, f"{name}:{key}")

    def test_the_shipped_production_numbers_give_a_64_mib_per_film_ceiling(self) -> None:
        """The ceiling the pilot has to reason about, derived from the tree rather than asserted."""
        with patch.dict(os.environ, {}, clear=True):
            mgr = self._mgr(from_compose=True)
        self.assertEqual(mgr.read_ahead_bytes, 67108864)
        self.assertEqual(mgr.max_cache_bytes, 268435456)
        self.assertEqual(mgr.block_size, 524288)
        self.assertEqual(mgr._reserve_ceiling_blocks(), mgr.read_ahead_bytes // mgr.block_size)

    def test_the_documented_dwell_is_the_governor_dwell_and_no_second_knob_forks_it(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            governor = _MockGovernor(mem_util=0.25, level=0)
            governor.settings = _GovernorSettings(30.0)
            mgr = self._mgr(resource_governor=governor)
            self.assertEqual(mgr._reserve.retire_dwell_seconds, 30.0)
            self.assertEqual(
                mgr.get_adaptive_advice()["reserve_budget"]["retire_dwell_seconds"], 30.0)
            self.assertEqual(self._mgr()._reserve.retire_dwell_seconds, DEFAULT_RETIRE_DWELL_SECONDS)

    def test_the_shipped_image_leaves_the_reserve_uncommitted(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            mgr = self._mgr()
            steps, _ = self._clocked(mgr)
            mgr._key_throughput_bps["k"] = 6_000_000.0
            mgr._key_instability["k"] = 0.9
            for tp, inst in steps[:8]:
                mgr._key_throughput_bps["k"] = tp
                mgr._key_instability["k"] = inst
                got = mgr.committed_stream_buffer_plan(key="k", bitrate_bps=REAL_MEDIAN_BITRATE)
                want = mgr.compute_stream_buffer_plan(key="k", bitrate_bps=REAL_MEDIAN_BITRATE)
                self.assertEqual(got.read_ahead_blocks, want.read_ahead_blocks)
            self.assertEqual(mgr._reserve.transitions, 0)


class ActivationProofTest(_Harness):
    """2. After the restart the operator reads the decision from the server, not from the file."""

    def test_the_effective_switch_is_readable_with_nobody_watching(self) -> None:
        for raw, expected in (("false", False), ("true", True), ("", False)):
            with self.subTest(value=raw), patch.dict(os.environ, {ENV_FLAG: raw}):
                advice = self._mgr().get_adaptive_advice()
                self.assertEqual(advice["reserve_item_diagnostics"]["enabled"], expected)
                self.assertIsNone(advice["reserve_item_diagnostics"]["committed"],
                                  "no viewer means no committed window, either way")
                self.assertEqual(advice["reserve_scope"], "idle")

    def test_the_activation_proof_carries_the_effective_rules_too(self) -> None:
        """The rules are process-wide, so they ride ``reserve_budget`` rather than a film's view."""
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            budget = self._mgr().get_adaptive_advice()["reserve_budget"]
        for key in ("retire_dwell_seconds", "dead_band_seconds", "max_keys", "tracked_keys"):
            self.assertIn(key, budget)
        self.assertEqual(budget["retire_dwell_seconds"], DEFAULT_RETIRE_DWELL_SECONDS)
        self.assertEqual(budget["max_keys"], 128)
        self.assertEqual(budget["tracked_keys"], 0)

    def test_a_panel_poll_with_no_viewer_creates_no_reserve_state(self) -> None:
        """``capabilities`` and the Admin V2 session panel both read this function.

        On 0.8.24 either poll committed a window under a stale or empty key, which spent a slot of
        the 128-key registry (evicting a real film's hold) and charged ``reserve_budget`` bytes no
        viewer was reading.  The switch must stay readable without the read costing anything.
        """
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._small()
            mgr.note_playback_item(OTHER, REAL_MEDIAN_BITRATE)  # a film somebody watched already
            for _ in range(40):
                mgr.get_adaptive_advice()
            advice = mgr.get_adaptive_advice()
        self.assertEqual(advice["reserve_budget"]["tracked_keys"], 0,
                         "polling opened a window nobody is reading")
        self.assertEqual(advice["reserve_budget"]["committed_blocks"], 0)
        self.assertEqual(advice["reserve_budget"]["transitions"], 0)
        self.assertIsNone(advice["reserve_item_diagnostics"]["committed"])
        self.assertTrue(advice["reserve_item_diagnostics"]["enabled"],
                        "the switch still reads as on without the read costing state")

    def test_a_live_viewer_still_moves_the_committed_window_it_is_told_about(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._small()
            now = [500.0]
            mgr._reserve._clock = lambda: now[0]
            mgr.note_playback_item(OTHER, REAL_MEDIAN_BITRATE)
            mgr._viewing_streams[OTHER] = 1
            mgr._key_throughput_bps[OTHER] = 3_500_000.0
            mgr._key_instability[OTHER] = 1.0
            deep = mgr.get_adaptive_advice()
            now[0] += 1.0
            mgr._key_throughput_bps[OTHER] = 10_000_000.0
            mgr._key_instability[OTHER] = 0.0
            held = mgr.get_adaptive_advice()
        self.assertEqual(deep["reserve_budget"]["tracked_keys"], 1)
        self.assertGreater(held["reserve_budget"]["committed_blocks"], 0)
        self.assertTrue(held["reserve_held"], "the watched film keeps its window through one sample")

    def test_the_diagnostics_do_not_report_an_experiment_that_was_never_started(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            mgr = self._mgr()
            mgr._reserve.commit("k", buffer_seconds=20.0, read_ahead_blocks=8, reason="balanced")
            advice = mgr.get_adaptive_advice()
        self.assertFalse(advice["reserve_item_diagnostics"]["enabled"])
        self.assertFalse(advice["reserve_budget"]["enabled"])
        self.assertEqual(advice["reserve_budget"]["transitions"], 0,
                         "a disabled hysteresis replays samples, it commits nothing")


class RamLimitTest(_Harness):
    """3. The hold is bytes; the pilot needs the total, not one film's view."""

    def test_the_budget_sums_the_committed_windows_of_every_film(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            # 1 MiB blocks so the reported MiB are exact rather than rounded to the same value.
            mgr = self._tiny(block_size=1 << 20, read_ahead_bytes=8 << 20, max_cache_bytes=64 << 20)
            mgr._reserve.commit("a", buffer_seconds=20.0, read_ahead_blocks=4, reason="balanced")
            mgr._reserve.commit("b", buffer_seconds=20.0, read_ahead_blocks=6, reason="unstable_link")
            budget = mgr.get_adaptive_advice()["reserve_budget"]
        self.assertEqual(budget["committed_blocks"], 10)
        self.assertEqual(budget["committed_mib"], 10.0)
        self.assertEqual(budget["deepest_file_mib"], 6.0)
        self.assertEqual(budget["tracked_keys"], 2)
        self.assertEqual(budget["block_bytes"], 1 << 20)
        self.assertEqual(budget["cache_budget_bytes"], 64 << 20)
        self.assertGreaterEqual(budget["per_file_ceiling_blocks"], 1)
        self.assertEqual(
            budget["committed_blocks"],
            sum(mgr._reserve.peek(k).read_ahead_blocks for k in ("a", "b")),
            "the total has to be the windows the hysteresis actually holds",
        )

    def test_at_the_shipped_production_values_one_film_can_hold_64_mib(self) -> None:
        """Worth stating out loud: the ceiling is a quarter of the ring buffer per film."""
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr(from_compose=True)
            mgr._key_throughput_bps["k"] = 1_000_000.0
            mgr._key_instability["k"] = 1.0  # the worst link asks for the widest window
            plan = mgr.committed_stream_buffer_plan(key="k", bitrate_bps=40_000_000)
            budget = mgr.get_adaptive_advice()["reserve_budget"]
        self.assertEqual(budget["block_bytes"], 524288)
        self.assertEqual(budget["cache_budget_bytes"], 268435456)
        self.assertEqual(budget["per_file_ceiling_blocks"], 128)
        self.assertEqual(budget["per_file_ceiling_mib"], 64.0)
        self.assertEqual(plan.read_ahead_blocks, 128)
        self.assertEqual(budget["committed_blocks"], 128, "the widest ask lands on the ceiling")
        self.assertEqual(budget["deepest_file_mib"], budget["committed_mib"],
                         "one held film is the whole reported budget")

    def test_inflight_reservations_shrink_the_ceiling_and_the_hold_follows(self) -> None:
        """The number the pilot watches has to move with the ring, not stay a constant."""
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._mgr(from_compose=True)
            mgr._key_throughput_bps["k"] = 1_000_000.0
            mgr._key_instability["k"] = 1.0
            wide = mgr.committed_stream_buffer_plan(key="k", bitrate_bps=40_000_000)
            mgr._reserved_inflight_bytes = 240 * 1024 * 1024  # background transfers claim the ring
            squeezed = mgr.committed_stream_buffer_plan(key="k", bitrate_bps=40_000_000)
            budget = mgr.get_adaptive_advice()["reserve_budget"]
        self.assertEqual(wide.read_ahead_blocks, 128)
        self.assertLess(budget["per_file_ceiling_blocks"], 128,
                        "the reported ceiling ignored the reservation")
        self.assertEqual(squeezed.reason, "memory_pressure")
        self.assertLessEqual(squeezed.read_ahead_blocks, budget["per_file_ceiling_blocks"])
        self.assertLess(budget["committed_blocks"], wide.read_ahead_blocks,
                        "a held window must give RAM back rather than wait out the dwell")

    def test_the_reported_ceiling_is_the_ceiling_the_plan_respects(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._tiny(read_ahead_bytes=16 * 1024)
            for reserved in (0, 40 * 1024, 60 * 1024, 63 * 1024, 1 << 20):
                mgr._reserved_inflight_bytes = reserved
                plan = mgr.committed_stream_buffer_plan(key="k", bitrate_bps=40_000_000)
                budget = mgr.get_adaptive_advice()["reserve_budget"]
                self.assertGreaterEqual(plan.read_ahead_blocks, 1, reserved)
                self.assertLessEqual(plan.read_ahead_blocks, budget["per_file_ceiling_blocks"],
                                     f"{reserved} reserved bytes: the plan outran the reported ceiling")
                self.assertLessEqual(budget["deepest_file_mib"], budget["per_file_ceiling_mib"],
                                     f"{reserved}: one film held more than its own ceiling")
                self.assertLessEqual(
                    budget["committed_mib"],
                    budget["tracked_keys"] * budget["per_file_ceiling_mib"] + 1e-9, reserved)

    def test_pressure_still_buys_back_the_ram_the_reserve_holds(self) -> None:
        """Deeper is immediate; under cache pressure the dwell must not delay the release."""
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._tiny(read_ahead_bytes=64 * 1024, max_cache_bytes=64 * 1024)
            steps, now = self._clocked(mgr)
            mgr._key_throughput_bps["k"] = 1_000_000.0
            mgr._key_instability["k"] = 1.0
            mgr.committed_stream_buffer_plan(key="k", bitrate_bps=REAL_MEDIAN_BITRATE)
            deep = mgr.get_adaptive_advice()["reserve_budget"]["committed_blocks"]
            mgr._reserved_inflight_bytes = int(0.9 * mgr.max_cache_bytes)
            mgr._key_throughput_bps["k"] = 40_000_000.0
            mgr._key_instability["k"] = 0.0
            squeezed = mgr.committed_stream_buffer_plan(key="k", bitrate_bps=REAL_MEDIAN_BITRATE)
            freed = mgr.get_adaptive_advice()["reserve_budget"]["committed_blocks"]
        self.assertGreater(deep, 1)
        self.assertEqual(squeezed.reason, "memory_pressure")
        self.assertLess(freed, deep, "the hold must come back within one sample under pressure")

    def test_the_tracked_state_stays_bounded_however_many_files_flap(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._tiny(read_ahead_bytes=8 * 1024)
            for i in range(500):
                mgr.committed_stream_buffer_plan(key=f"tg:-1001:{i}:doc", bitrate_bps=8_000_000)
            budget = mgr.get_adaptive_advice()["reserve_budget"]
        self.assertLessEqual(budget["tracked_keys"], 128)
        self.assertLessEqual(budget["committed_blocks"],
                             128 * budget["per_file_ceiling_blocks"])


class BadAndStaleDataTest(_Harness):
    """4. Wrong inputs may not produce advice a released client has to reject."""

    GARBAGE = (
        {"bitrate": 0, "instability": 0.0, "throughput": 0.0},
        {"bitrate": -5, "instability": 1.0, "throughput": -1.0},
        {"bitrate": 10 ** 12, "instability": 5.0, "throughput": 1e9},
        {"bitrate": 4_000_000, "instability": float("nan"), "throughput": float("inf")},
        {"bitrate": 4_000_000, "instability": 1.0, "throughput": float("nan")},
    )

    def _assert_contract(self, advice: dict) -> None:
        self.assertIn(advice["recommended_profile"], PROFILES)
        self.assertGreater(advice["target_buffer_seconds"], 0)
        self.assertLessEqual(advice["target_buffer_seconds"], 60.0)
        self.assertTrue(0 < advice["min_buffer_ms"] <= advice["max_buffer_ms"])
        self.assertTrue(0 < advice["rebuffer_ms"] <= advice["max_buffer_ms"])
        self.assertTrue(1 <= advice["parallel_downloads"] <= 4)
        self.assertIn(advice["reserve_scope"], ("item", "global", "idle"))
        budget = advice["reserve_budget"]
        for key in ("committed_blocks", "deepest_file_blocks", "tracked_keys", "block_bytes",
                    "cache_budget_bytes", "per_file_ceiling_blocks", "reserved_inflight_bytes",
                    "max_keys"):
            self.assertIsInstance(budget[key], int, key)
        for key in ("committed_mib", "deepest_file_mib", "per_file_ceiling_mib",
                    "retire_dwell_seconds", "dead_band_seconds"):
            self.assertIsInstance(budget[key], (int, float), key)
            self.assertGreaterEqual(budget[key], 0.0, key)

    def test_nonsense_bitrate_instability_or_throughput_stays_in_contract(self) -> None:
        for case in self.GARBAGE:
            with self.subTest(**case), patch.dict(os.environ, {ENV_FLAG: "1"}):
                mgr = self._small()
                mgr.note_playback_item("k", case["bitrate"] or REAL_MEDIAN_BITRATE)
                mgr._viewing_streams["k"] = 1
                mgr._key_instability["k"] = case["instability"]
                mgr._key_throughput_bps["k"] = case["throughput"]
                mgr.committed_stream_buffer_plan(key="k", bitrate_bps=case["bitrate"])
                self._assert_contract(mgr.get_adaptive_advice())

    def test_negative_reservation_bookkeeping_cannot_inflate_the_window(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._tiny(max_cache_bytes=32 * 1024)
            mgr._reserved_inflight_bytes = -500_000
            plan = mgr.committed_stream_buffer_plan(key="k", bitrate_bps=40_000_000)
            budget = mgr.get_adaptive_advice()["reserve_budget"]
        self.assertGreaterEqual(plan.read_ahead_blocks, 1)
        self.assertLessEqual(budget["per_file_ceiling_blocks"],
                             mgr.read_ahead_bytes // mgr.block_size,
                             "a corrupt reservation must not widen the window past read-ahead")

    def test_a_viewing_count_nobody_decremented_is_not_reported_as_a_live_film(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._small()
            mgr.note_playback_item("k", REAL_MEDIAN_BITRATE)
            mgr._viewing_streams["k"] = 1
            self.assertEqual(mgr.get_adaptive_advice()["reserve_scope"], "item")
            mgr._viewing_streams["k"] = 0  # the viewer is gone, the entry stayed behind
            stale = mgr.get_adaptive_advice()
        self.assertEqual(stale["reserve_scope"], "idle",
                         "a zero count must not keep claiming a live film")
        self.assertEqual(stale["reserve_live_items"], 0)

    def test_two_live_films_never_present_the_last_watched_as_the_callers_own(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._small()
            mgr.note_playback_item("k", REAL_MEDIAN_BITRATE)
            mgr.note_playback_item(OTHER, 9_000_000)
            mgr._viewing_streams["k"] = 1
            mgr._viewing_streams[OTHER] = 3
            advice = mgr.get_adaptive_advice()
        self.assertEqual(advice["reserve_scope"], "global")
        self.assertEqual(advice["reserve_live_items"], 2)

    def test_the_switch_never_resizes_background_work(self) -> None:
        """ML/sync sizing is the background path: the reserve must not touch it, so no new fetch."""
        plans = {}
        for raw in ("0", "1"):
            with patch.dict(os.environ, {ENV_FLAG: raw}):
                mgr = self._mgr(from_compose=True)
                steps, _ = self._clocked(mgr)
                mgr._key_throughput_bps["k"] = 6_000_000.0
                mgr._key_instability["k"] = 0.9
                plans[raw] = [
                    (p.read_ahead_blocks, p.buffer_seconds, p.reason, p.stream_workers)
                    for p in (mgr.committed_stream_buffer_plan(
                        key="k", bitrate_bps=REAL_MEDIAN_BITRATE, background=True) for _ in steps)
                ]
                self.assertEqual(mgr._reserve.transitions, 0, "background must not commit a reserve")
        self.assertEqual(plans["0"], plans["1"], "the flag changed the background plan")


class WithdrawalTest(_Harness):
    """5. Off has to mean off, and it has to be provable after the restart."""

    def _hour_plan(self, raw: str):
        with patch.dict(os.environ, {ENV_FLAG: raw}):
            mgr = self._small()
            steps, now = self._clocked(mgr)
            committed, desired = [], []
            for tp, inst in steps:
                mgr._key_throughput_bps["k"] = tp
                mgr._key_instability["k"] = inst
                committed.append(mgr.committed_stream_buffer_plan(
                    key="k", bitrate_bps=REAL_MEDIAN_BITRATE).read_ahead_blocks)
                desired.append(mgr.compute_stream_buffer_plan(
                    key="k", bitrate_bps=REAL_MEDIAN_BITRATE).read_ahead_blocks)
                now[0] += SAMPLE_INTERVAL_S
            return committed, desired, mgr.get_adaptive_advice()["reserve_budget"]

    def test_the_restarted_process_reproduces_the_pre_activation_numbers_exactly(self) -> None:
        on_committed, on_desired, _ = self._hour_plan("1")
        self.assertGreater(_flips(on_committed), 0, "the pilot must change something to undo")
        self.assertNotEqual(on_committed, on_desired)
        off_committed, off_desired, budget = self._hour_plan("0")
        self.assertEqual(off_committed, off_desired, "off must replay the instantaneous plan")
        self.assertEqual(budget["committed_blocks"], 0)
        self.assertEqual(budget["transitions"], 0)
        self.assertEqual(budget["holds"], 0)
        self.assertFalse(budget["enabled"])

    def test_withdrawal_is_a_restart_and_the_restarted_manager_holds_nothing(self) -> None:
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            warm = self._small()
            warm._reserve.commit("k", buffer_seconds=40.0, read_ahead_blocks=12, reason="unstable_link")
            self.assertEqual(warm.get_adaptive_advice()["reserve_budget"]["committed_blocks"], 12)
            with patch.dict(os.environ, {ENV_FLAG: "0"}):
                self.assertTrue(warm._reserve.enabled,
                                "the live process keeps its decision: the env alone changes nothing")
        with patch.dict(os.environ, {ENV_FLAG: "0"}):
            cold = self._small()
            budget = cold.get_adaptive_advice()["reserve_budget"]
            plan = cold.committed_stream_buffer_plan(key="k", bitrate_bps=8_000_000)
            instant = cold.compute_stream_buffer_plan(key="k", bitrate_bps=8_000_000)
        self.assertEqual(budget["committed_blocks"], 0)
        self.assertEqual(budget["tracked_keys"], 0)
        self.assertFalse(budget["enabled"])
        self.assertEqual((plan.read_ahead_blocks, plan.reason),
                         (instant.read_ahead_blocks, instant.reason),
                         "off means the instantaneous plan, exactly")

    def test_a_cleared_manager_forgets_every_committed_window(self) -> None:
        rs = ReserveHysteresis(clock=lambda: 1.0, enabled=True)
        rs.commit("a", buffer_seconds=30.0, read_ahead_blocks=12, reason="unstable_link")
        rs.commit("b", buffer_seconds=30.0, read_ahead_blocks=9, reason="unstable_link")
        self.assertEqual(rs.aggregate()["committed_blocks"], 21)
        rs.clear()
        empty = rs.aggregate()
        self.assertEqual(empty["committed_blocks"], 0)
        self.assertEqual(empty["tracked_keys"], 0)
        self.assertEqual(empty["deepest_file_blocks"], 0)
        self.assertIsNone(rs.diagnostics("a")["committed"])
        self.assertEqual(rs.diagnostics("a")["enabled"], True, "the switch is not the state")

    def test_the_advice_surface_stays_additive_after_all_of_this(self) -> None:
        v824 = {
            "abandoned_cancel_bytes", "cancelled_post_seek_bytes", "cancelled_post_seek_jobs",
            "desired_buffer_seconds", "ewma_throughput_mbps", "max_buffer_ms", "memory_pressure",
            "min_buffer_ms", "parallel_downloads", "reason", "rebuffer_ms", "recommended_profile",
            "reserve_for_active_item", "reserve_held", "reserve_transitions", "target_buffer_seconds",
        }
        with patch.dict(os.environ, {ENV_FLAG: "1"}):
            mgr = self._small()
            mgr.note_playback_item("k", REAL_MEDIAN_BITRATE)
            mgr._viewing_streams["k"] = 1
            mgr.committed_stream_buffer_plan(key="k", bitrate_bps=REAL_MEDIAN_BITRATE)
            advice = mgr.get_adaptive_advice()
        added = set(advice) - v824
        self.assertTrue(v824 <= set(advice))
        # Named, not counted: three keys bind the answer to the asking session (TV) and four
        # describe the process-wide reserve, which are two different questions and both have to
        # be answerable in one payload.  A count would also pass if one of them disappeared.
        self.assertEqual(added, PILOT_ADVICE_KEYS, f"the pilot surface changed: {sorted(added)}")
        self.assertIn("reserve_budget", added)


if __name__ == "__main__":
    unittest.main(verbosity=2)
