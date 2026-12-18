"""Deterministic TG05-TG08 routing regressions and before/after harness.

Uses the real TelegramAccountRouter, the real retry_stream and the in-memory
account/channel store with synthetic accounts, fake clients and a controlled
monotonic clock. No Telegram session, database, media or network is touched.

Run ``python tests/test_telegram_routing_084.py --json`` from a repository
checkout to compare the same scenarios on that checkout's code.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from resolver.providers import telegram_router as router_mod
from common.managed_sources import canonical_channel_id
from resolver.providers.telegram_account_store import (
    _MEMORY_ACCOUNTS,
    _MEMORY_CHANNEL_ACCESS,
    _MEMORY_CHANNEL_STATES,
    set_channel_access,
    set_memory_only_mode,
    upsert_account,
)
from resolver.providers.telegram_retry import is_retryable, retry_stream
from resolver.providers.telegram_router import TelegramAccountRouter


CH1 = "-1001000001"
CH2 = "-1001000002"


def range_bytes(offset: int, length: int) -> bytes:
    return bytes(((offset + i) * 37 + ((offset + i) >> 8) + 11) & 0xFF for i in range(length))


class FakeClock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeTelethonClient:
    def is_connected(self) -> bool:
        return True

    async def connect(self) -> None:
        return None

    async def is_user_authorized(self) -> bool:
        return True

    async def disconnect(self) -> None:
        return None


class FloodWaitError(Exception):
    def __init__(self, seconds: int = 10) -> None:
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


async def _all_authorized(account_ids):
    return list(account_ids)


class SyntheticRoutingEnv:
    def __init__(self, *, max_leases_per_account: int | None = None) -> None:
        self.clock = FakeClock()
        self.max_leases_per_account = max_leases_per_account
        self.router: TelegramAccountRouter | None = None
        self.behaviors: dict[tuple[str, str], str] = {}
        self.holds: dict[tuple[str, str], list[tuple[asyncio.Event, asyncio.Event]]] = {}
        self.stats = {
            "ranges": 0,
            "successes": 0,
            "errors": 0,
            "choices": Counter(),
            "attempts": Counter(),
            "wait_s": 0.0,
            "db_ops": 0,
            "range_mismatches": 0,
            "account_switch_in_range": 0,
            "leaked_leases": 0,
            "account_leak_in_errors": 0,
            "error_messages": [],
        }
        self._tmp = None
        self._patches = []
        self._baseline_leases: dict[str, int] = {}

    async def __aenter__(self):
        set_memory_only_mode(True)
        _MEMORY_ACCOUNTS.clear()
        _MEMORY_CHANNEL_ACCESS.clear()
        _MEMORY_CHANNEL_STATES.clear()
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        for account_id in ("acc_a", "acc_b"):
            session = root / f"{account_id}.session"
            session.write_bytes(b"synthetic-session")
            upsert_account(account_id, label=account_id, session_file=str(session), enabled=True)
        self.router = TelegramAccountRouter(
            clock=self.clock.monotonic,
            max_leases_per_account=self.max_leases_per_account,
        )
        self.router._client_factory = lambda _path, _api_id, _api_hash: FakeTelethonClient()
        auth_patch = patch(
            "resolver.providers.telegram_router.authorized_account_ids",
            _all_authorized,
        )
        auth_patch.start()
        self._patches.append(auth_patch)

        for name in ("list_accounts", "list_channel_access", "get_account", "set_channel_access"):
            original = getattr(router_mod, name)

            def make_wrapper(fn):
                def wrapper(*args, **kwargs):
                    self.stats["db_ops"] += 1
                    return fn(*args, **kwargs)
                return wrapper

            p = patch.object(router_mod, name, make_wrapper(original))
            p.start()
            self._patches.append(p)

        async def fake_sleep(delay):
            delay = max(0.0, float(delay))
            if delay:
                self.clock.advance(delay)
                self.stats["wait_s"] += delay

        sleep_patch = patch("asyncio.sleep", fake_sleep)
        sleep_patch.start()
        self._patches.append(sleep_patch)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        for p in reversed(self._patches):
            p.stop()
        self._patches.clear()
        if self._tmp is not None:
            self._tmp.cleanup()
        _MEMORY_ACCOUNTS.clear()
        _MEMORY_CHANNEL_ACCESS.clear()
        _MEMORY_CHANNEL_STATES.clear()
        set_memory_only_mode(False)
        return False

    def set_behavior(self, account: str, channel: str, behavior: str) -> None:
        self.behaviors[(account, channel)] = behavior

    def hold_next(self, account: str, channel: str) -> tuple[asyncio.Event, asyncio.Event]:
        entered = asyncio.Event()
        release = asyncio.Event()
        self.holds.setdefault((account, channel), []).append((entered, release))
        return entered, release

    async def _attempt(self, account: str, channel: str, offset: int, length: int) -> bytes:
        router = self.router
        assert router is not None
        self.stats["attempts"][account] += 1
        async with router.channel_lease(channel, affinity_account=account) as (aid, _client):
            if aid != account:
                self.stats["account_switch_in_range"] += 1
            hooks = self.holds.get((aid, channel))
            if hooks:
                entered, release = hooks.pop(0)
                entered.set()
                await release.wait()
            behavior = self.behaviors.get((aid, channel), "ok")
            if behavior == "unresolved":
                # Model the bounded get_entity warm-up sleeps before giving up.
                await asyncio.sleep(1.0)
                raise ValueError(
                    "Could not find the input entity for PeerChannel(channel_id=1001000001)"
                )
            if behavior == "timeout":
                raise TimeoutError("Telegram request timed out")
            if behavior == "floodwait":
                raise FloodWaitError(10)
            data = range_bytes(offset, length)
            record_success = getattr(router, "record_channel_success", None)
            if callable(record_success):
                record_success(aid, channel)
            return data

    async def do_range(  # noqa: C901 - deterministic harness records all failure branches
        self, channel: str, offset: int = 0, length: int = 8192
    ) -> tuple[bool, str | None, bytes]:
        router = self.router
        assert router is not None
        self.stats["ranges"] += 1
        try:
            chosen = await router.select_eligible_account(channel)
        except Exception as exc:
            self.stats["errors"] += 1
            message = str(exc)
            self.stats["error_messages"].append(message)
            if "acc_a" in message or "acc_b" in message:
                self.stats["account_leak_in_errors"] += 1
            return False, None, b""

        self.stats["choices"][chosen] += 1
        seen_attempt_accounts: set[str] = set()

        async def factory():
            data = await self._attempt(chosen, channel, offset, length)
            seen_attempt_accounts.add(chosen)
            yield data

        def retryable(exc: BaseException) -> bool:
            if getattr(exc, "seconds", None) is not None:
                return False
            if "floodwait" in type(exc).__name__.casefold():
                return False
            return is_retryable(exc)

        try:
            chunks = []
            async for chunk in retry_stream(factory, retryable=retryable):
                chunks.append(chunk)
            data = b"".join(chunks)
            if data != range_bytes(offset, length):
                self.stats["range_mismatches"] += 1
            self.stats["successes"] += 1
            return True, chosen, data
        except Exception as exc:
            self.stats["errors"] += 1
            message = str(exc)
            self.stats["error_messages"].append(message)
            if "acc_a" in message or "acc_b" in message:
                self.stats["account_leak_in_errors"] += 1
            return False, chosen, b""

    def finish_checks(self) -> None:
        router = self.router
        assert router is not None
        baseline = dict(self._baseline_leases)
        for account_id, count in router._active_leases.items():
            if count != baseline.get(account_id, 0):
                self.stats["leaked_leases"] += 1
        if any(router._active_leases.values()) and not baseline:
            self.stats["leaked_leases"] += 1

    def result(self) -> dict:
        self.finish_checks()
        s = self.stats
        return {
            "requests": s["ranges"],
            "successes": s["successes"],
            "errors": s["errors"],
            "choices_a": s["choices"].get("acc_a", 0),
            "choices_b": s["choices"].get("acc_b", 0),
            "attempts_a": s["attempts"].get("acc_a", 0),
            "attempts_b": s["attempts"].get("acc_b", 0),
            "attempts_total": sum(s["attempts"].values()),
            "wait_s": round(s["wait_s"], 3),
            "db_ops": s["db_ops"],
            "range_mismatches": s["range_mismatches"],
            "account_switch_in_range": s["account_switch_in_range"],
            "leaked_leases": s["leaked_leases"],
            "account_leak_in_errors": s["account_leak_in_errors"],
            "recovery_s": None,
        }


def set_access(account: str, channel: str, status: str, *, reason: str = "", recheck: bool = False):
    set_channel_access(account, channel, status, reason_code=reason, recheck_required=recheck)


async def scenario_healthy_ab_concurrent(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "accessible")
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "ok")
    entered, release = env.hold_next("acc_a", CH1)
    first = asyncio.create_task(env.do_range(CH1, 0, 8192))
    await entered.wait()
    second = asyncio.create_task(env.do_range(CH1, 8192, 8192))
    await asyncio.wait_for(second, timeout=2.0)
    release.set()
    await first
    return env.result()


async def scenario_timeout_b(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "accessible", reason="timeout", recheck=True)
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "timeout")
    env._baseline_leases["acc_a"] = 1
    env.router._active_leases["acc_a"] = 1
    for i in range(3):
        await env.do_range(CH1, i * 8192, 8192)
    return env.result()


async def scenario_b_unresolved_a_flood(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "unknown", reason="entity_unresolved", recheck=True)
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "unresolved")
    env.router.record_flood_wait("acc_a", 10)
    for i in range(6):
        await env.do_range(CH1, i * 8192, 8192)
    # Advance just past A's FloodWait and request again: A must recover.
    env.clock.advance(10.0)
    ok, chosen, _ = await env.do_range(CH1, 6 * 8192, 8192)
    result = env.result()
    result["recovered_by"] = chosen if ok else None
    return result


async def scenario_both_unknown_new_channel(env: SyntheticRoutingEnv):
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "ok")
    for i in range(3):
        await env.do_range(CH1, i * 8192, 8192)
    return env.result()


async def scenario_both_unresolved(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "unknown", reason="entity_unresolved", recheck=True)
    set_access("acc_b", CH1, "unknown", reason="entity_unresolved", recheck=True)
    env.set_behavior("acc_a", CH1, "unresolved")
    env.set_behavior("acc_b", CH1, "unresolved")
    for i in range(6):
        await env.do_range(CH1, i * 8192, 8192)
    return env.result()


async def scenario_only_a(env: SyntheticRoutingEnv):
    _MEMORY_ACCOUNTS.pop("acc_b", None)
    set_access("acc_a", CH1, "accessible")
    env.set_behavior("acc_a", CH1, "ok")
    for i in range(6):
        await env.do_range(CH1, i * 8192, 8192)
    return env.result()


async def scenario_only_single_unknown_new_channel(env: SyntheticRoutingEnv):
    _MEMORY_ACCOUNTS.pop("acc_b", None)
    env.set_behavior("acc_a", CH1, "ok")
    ok, chosen, _ = await env.do_range(CH1, 0, 8192)
    result = env.result()
    result["recovered_by"] = chosen if ok else None
    return result


async def scenario_busy_slots(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "accessible")
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "ok")
    env._baseline_leases["acc_a"] = 1
    env.router._active_leases["acc_a"] = 1
    await env.do_range(CH1, 0, 8192)
    return env.result()


async def scenario_flood_wait(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "accessible")
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "ok")
    env._baseline_leases["acc_a"] = 1
    env.router._active_leases["acc_a"] = 1
    env.router.record_flood_wait("acc_b", 10)
    await env.do_range(CH1, 0, 8192)  # B honors FloodWait, A serves
    env.clock.advance(10.0)
    await env.do_range(CH1, 8192, 8192)  # B is eligible again and less loaded
    return env.result()


async def scenario_recovery_after_failure(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "accessible")
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "timeout")
    env._baseline_leases["acc_a"] = 1
    env.router._active_leases["acc_a"] = 1
    await env.do_range(CH1, 0, 8192)
    failed_at = env.clock.now
    # While the pair is cooling down, A serves immediately.
    await env.do_range(CH1, 8192, 8192)
    # B resolves while A is temporarily unavailable (FloodWait).
    env.set_behavior("acc_b", CH1, "ok")
    env.router.record_flood_wait("acc_a", 1000)
    env.clock.advance(30.0)  # short transient retry window expires
    ok, chosen, _ = await env.do_range(CH1, 16384, 8192)
    recovery_s = env.clock.now - failed_at if ok and chosen == "acc_b" else None
    # Next request must keep using the recovered healthy B (in-memory recovery).
    ok2, chosen2, _ = await env.do_range(CH1, 24576, 8192)
    result = env.result()
    result["recovery_s"] = recovery_s
    result["recovered_by"] = chosen if ok else None
    result["after_recovery_by"] = chosen2 if ok2 else None
    return result


async def scenario_parallel_state_change(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "accessible")
    env.set_behavior("acc_a", CH1, "timeout")
    env.set_behavior("acc_b", CH1, "ok")
    entered_a, release_a = env.hold_next("acc_a", CH1)
    first = asyncio.create_task(env.do_range(CH1, 0, 8192))
    await entered_a.wait()
    second = asyncio.create_task(env.do_range(CH1, 8192, 8192))
    await asyncio.wait_for(second, timeout=2.0)
    release_a.set()
    await first
    # A failed in flight; a later request must use B, while A's own request never switched.
    await env.do_range(CH1, 16384, 8192)
    return env.result()


async def scenario_second_channel_same_account(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "accessible")
    set_access("acc_a", CH2, "accessible")
    set_access("acc_b", CH2, "unknown", reason="entity_unresolved", recheck=True)
    env.set_behavior("acc_a", CH1, "timeout")
    env.set_behavior("acc_b", CH1, "ok")
    env.set_behavior("acc_a", CH2, "ok")
    env.set_behavior("acc_b", CH2, "unresolved")
    # A times out on CH1; only that pair is cooled down. CH2 on A stays healthy.
    env.router.handle_request_exception("acc_a", CH1, TimeoutError("timeout"))
    await env.do_range(CH1, 0, 8192)
    await env.do_range(CH2, 0, 8192)
    return env.result()


async def scenario_seek(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "accessible")
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "ok")
    env._baseline_leases["acc_a"] = 1
    env.router._active_leases["acc_a"] = 1
    await env.do_range(CH1, 788365312, 65536)
    await env.do_range(CH1, 788430848, 65536)
    return env.result()


async def scenario_background(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "accessible")
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "ok")
    entered, release = env.hold_next("acc_a", CH1)
    playback = asyncio.create_task(env.do_range(CH1, 0, 8192))
    await entered.wait()
    # A background 4 KiB read runs while playback holds A's lease.
    background = asyncio.create_task(env.do_range(CH1, 0, 4096))
    await asyncio.wait_for(background, timeout=2.0)
    release.set()
    await playback
    return env.result()


async def scenario_retry_after_expiry(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "unknown", reason="entity_unresolved", recheck=True)
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "unresolved")
    env.router.record_flood_wait("acc_a", 1000)
    await env.do_range(CH1, 0, 8192)  # B fails -> unresolved cooldown
    failed_at = env.clock.now
    await env.do_range(CH1, 8192, 8192)  # fast fail, no new B attempt
    env.set_behavior("acc_b", CH1, "ok")
    env.clock.advance(300.0)
    ok, chosen, _ = await env.do_range(CH1, 16384, 8192)
    result = env.result()
    result["recovery_s"] = round(env.clock.now - failed_at, 3) if ok else None
    result["recovered_by"] = chosen if ok else None
    return result


async def scenario_parallel_avalanche(env: SyntheticRoutingEnv):
    set_access("acc_a", CH1, "accessible")
    set_access("acc_b", CH1, "unknown", reason="entity_unresolved", recheck=True)
    env.set_behavior("acc_a", CH1, "ok")
    env.set_behavior("acc_b", CH1, "unresolved")
    env.router.record_flood_wait("acc_a", 1000)
    await env.do_range(CH1, 0, 8192)  # prime the pair cooldown
    env.clock.advance(300.0)  # retry window is now open
    env.set_behavior("acc_b", CH1, "ok")
    entered, release = env.hold_next("acc_b", CH1)
    first = asyncio.create_task(env.do_range(CH1, 8192, 8192))
    await entered.wait()
    others = await asyncio.gather(
        env.do_range(CH1, 16384, 8192),
        env.do_range(CH1, 24576, 8192),
    )
    release.set()
    first_result = await first
    results = [first_result, *others]
    result = env.result()
    result["parallel_successes"] = sum(1 for ok, _, _ in results if ok)
    return result


SCENARIOS = {
    "healthy_ab_concurrent": scenario_healthy_ab_concurrent,
    "timeout_b": scenario_timeout_b,
    "b_unresolved_a_flood": scenario_b_unresolved_a_flood,
    "both_unknown_new_channel": scenario_both_unknown_new_channel,
    "both_unresolved": scenario_both_unresolved,
    "only_a": scenario_only_a,
    "only_single_unknown_new_channel": scenario_only_single_unknown_new_channel,
    "busy_slots": scenario_busy_slots,
    "flood_wait": scenario_flood_wait,
    "recovery_after_failure": scenario_recovery_after_failure,
    "parallel_state_change": scenario_parallel_state_change,
    "second_channel_same_account": scenario_second_channel_same_account,
    "seek": scenario_seek,
    "background": scenario_background,
    "retry_after_expiry": scenario_retry_after_expiry,
    "parallel_avalanche": scenario_parallel_avalanche,
}


async def collect_results() -> dict:
    results = {}
    for name, fn in SCENARIOS.items():
        kwargs = {"max_leases_per_account": 1} if name == "busy_slots" else {}
        async with SyntheticRoutingEnv(**kwargs) as env:
            results[name] = await fn(env)
    return results


class TestTelegramRouting084(unittest.IsolatedAsyncioTestCase):
    async def _run(self, name: str, **kwargs):
        async with SyntheticRoutingEnv(**kwargs) as env:
            return await SCENARIOS[name](env)

    async def test_tg05_timeout_b_three_ranges_prefer_healthy_a(self):
        result = await self._run("timeout_b")
        self.assertEqual(result["successes"], 3)
        self.assertEqual(result["errors"], 0)
        self.assertEqual(result["choices_b"], 0)
        self.assertEqual(result["choices_a"], 3)
        self.assertEqual(result["attempts_b"], 0)
        self.assertEqual(result["wait_s"], 0.0)
        self.assertEqual(result["leaked_leases"], 0)
        self.assertEqual(result["range_mismatches"], 0)

    async def test_tg05_unresolved_b_six_ranges_bounded_and_recovered_by_a(self):
        result = await self._run("b_unresolved_a_flood")
        self.assertEqual(result["recovered_by"], "acc_a")
        self.assertLessEqual(result["attempts_b"], 1)
        self.assertEqual(result["attempts_a"], 1)
        self.assertEqual(result["successes"], 1)
        self.assertEqual(result["account_leak_in_errors"], 0)
        self.assertEqual(result["leaked_leases"], 0)

    async def test_tg06_tiers_and_first_read_and_single_account(self):
        healthy = await self._run("healthy_ab_concurrent")
        self.assertEqual((healthy["choices_a"], healthy["choices_b"]), (1, 1))
        self.assertEqual(healthy["successes"], 2)

        fresh = await self._run("both_unknown_new_channel")
        self.assertEqual(fresh["successes"], 3)
        self.assertEqual(fresh["errors"], 0)

        single = await self._run("only_a")
        self.assertEqual(single["successes"], 6)
        self.assertEqual(single["choices_a"], 6)

        single_unknown = await self._run("only_single_unknown_new_channel")
        self.assertEqual(single_unknown["successes"], 1)
        self.assertEqual(single_unknown["recovered_by"], "acc_a")

    async def test_tg06_busy_slots_flood_wait_and_seek(self):
        busy = await self._run("busy_slots", max_leases_per_account=1)
        self.assertEqual(busy["choices_b"], 1)
        self.assertEqual(busy["successes"], 1)

        flood = await self._run("flood_wait")
        self.assertEqual(flood["successes"], 2)
        self.assertEqual(flood["choices_a"], 1)
        self.assertEqual(flood["choices_b"], 1)

        seek = await self._run("seek")
        self.assertEqual(seek["successes"], 2)
        self.assertEqual(seek["range_mismatches"], 0)
        self.assertEqual(seek["choices_b"], 2)

    async def test_tg07_pair_cooldown_recovery_single_flight_and_channel_isolation(self):
        recovery = await self._run("recovery_after_failure")
        self.assertEqual(recovery["recovered_by"], "acc_b")
        self.assertEqual(recovery["after_recovery_by"], "acc_b")
        self.assertEqual(recovery["recovery_s"], 30.0)
        self.assertEqual(recovery["leaked_leases"], 0)

        expiry = await self._run("retry_after_expiry")
        self.assertEqual(expiry["choices_b"], 2)
        self.assertEqual(expiry["recovered_by"], "acc_b")
        self.assertEqual(expiry["recovery_s"], 300.0)
        self.assertEqual(expiry["errors"], 2)

        avalanche = await self._run("parallel_avalanche")
        self.assertEqual(avalanche["parallel_successes"], 1)
        self.assertEqual(avalanche["choices_b"], 2)  # primed failure + one half-open retry
        self.assertEqual(avalanche["attempts_b"], 2)
        self.assertEqual(avalanche["errors"], 3)

        channel = await self._run("second_channel_same_account")
        self.assertEqual(channel["choices_b"], 1)  # CH1 failover to B
        self.assertEqual(channel["choices_a"], 1)  # CH2 still uses healthy A
        self.assertEqual(channel["successes"], 2)
        self.assertEqual(channel["account_leak_in_errors"], 0)

    async def test_tg06_access_tier_order_including_history_errors_and_denial(self):
        async def choose(a_state, b_state, *, a_load=0, b_load=0):
            async with SyntheticRoutingEnv() as env:
                for account, state in (("acc_a", a_state), ("acc_b", b_state)):
                    if state is None:
                        continue
                    set_access(account, CH1, state[0], reason=state[1], recheck=state[2])
                env.router._active_leases["acc_a"] = a_load
                env.router._active_leases["acc_b"] = b_load
                return await env.router.select_eligible_account(CH1)

        clean = ("accessible", "", False)
        degraded = ("accessible", "timeout", True)
        temporary = ("temporary_error", "timeout", True)
        unresolved = ("unknown", "entity_unresolved", True)

        # Confirmed clean wins even when it already carries an active lease.
        self.assertEqual(await choose(clean, degraded, a_load=1, b_load=0), "acc_a")
        # Last confirmed access with a recent failure beats unresolved/no history.
        self.assertEqual(await choose(degraded, unresolved, a_load=1, b_load=0), "acc_a")
        # Temporary error is distinguishable from never-seen history.
        self.assertEqual(await choose(temporary, None, a_load=1, b_load=0), "acc_a")
        # A never-seen channel is tried before a known unresolved pair.
        self.assertEqual(await choose(unresolved, None, a_load=0, b_load=0), "acc_b")
        # Equal tiers still use least-loaded selection, so healthy B works.
        self.assertEqual(await choose(clean, clean, a_load=1, b_load=0), "acc_b")
        # Single account with a fresh unresolved entry remains selectable.
        async with SyntheticRoutingEnv() as env:
            set_access("acc_a", CH1, "unknown", reason="entity_unresolved", recheck=True)
            _MEMORY_ACCOUNTS.pop("acc_b", None)
            self.assertEqual(await env.router.select_eligible_account(CH1), "acc_a")

        # Permanent denial is excluded while fresh, and only rechecked after TTL.
        async with SyntheticRoutingEnv() as env:
            set_access("acc_a", CH1, "no_access", reason="account_read_denied")
            set_access("acc_b", CH1, "no_access", reason="account_read_denied")
            with self.assertRaises(RuntimeError):
                await env.router.select_eligible_account(CH1)
            key = canonical_channel_id(CH1)
            _MEMORY_CHANNEL_ACCESS[("acc_a", key)].last_checked_at = (
                datetime.now(timezone.utc) - timedelta(hours=2)
            )
            self.assertEqual(await env.router.select_eligible_account(CH1), "acc_a")

    async def test_tg08_download_range_records_success_on_first_chunk(self):
        from resolver.providers.telegram import TelegramProvider

        async with SyntheticRoutingEnv() as env:
            set_access("acc_a", CH1, "accessible")
            set_access("acc_b", CH1, "unknown", reason="entity_unresolved", recheck=True)
            env.router.handle_request_exception("acc_a", CH1, TimeoutError("transient"))
            key = ("acc_a", canonical_channel_id(CH1))
            self.assertIn(key, env.router._channel_failures)

            prov = TelegramProvider()

            async def fake_range_once(ref, offset, length, affinity_account=None):
                yield b"range-payload"

            with patch.object(prov, "_download_range_once", side_effect=fake_range_once), \
                    patch("resolver.providers.telegram.is_channel_authorized", return_value=True), \
                    patch("resolver.providers.telegram_router.get_telegram_router", return_value=env.router), \
                    patch.object(env.router, "select_eligible_account", return_value="acc_a"):
                chunks = [chunk async for chunk in prov.download_range(f"{CH1}:1:u1", 0, 13)]

            self.assertEqual(chunks, [b"range-payload"])
            self.assertNotIn(key, env.router._channel_failures)
            self.assertIn(key, env.router._channel_confirmed)
            self.assertEqual(await env.router.select_eligible_account(CH1), "acc_a")

    async def test_tg08_parallel_state_change_background_and_no_account_leak(self):
        parallel = await self._run("parallel_state_change")
        self.assertEqual(parallel["account_switch_in_range"], 0)
        self.assertEqual(parallel["leaked_leases"], 0)
        self.assertGreaterEqual(parallel["successes"], 2)
        self.assertEqual(parallel["range_mismatches"], 0)

        background = await self._run("background")
        self.assertEqual(background["successes"], 2)
        self.assertEqual(background["choices_b"], 1)
        self.assertEqual(background["leaked_leases"], 0)
        self.assertEqual(background["account_leak_in_errors"], 0)


if __name__ == "__main__":
    if "--json" in sys.argv:
        sys.stdout.write(json.dumps(asyncio.run(collect_results()), indent=2, sort_keys=True) + "\n")
    else:
        unittest.main()
