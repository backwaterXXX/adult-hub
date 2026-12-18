"""PostgreSQL integration tests for the 0.8.4 account routing (TG05–TG09).

The unit suite in tests/test_telegram_routing_084.py drives a memory store, so it
cannot prove what is written to the database or what a fresh process reads back
after a restart. These tests use the real account store, the real channel-access
table and the real TelegramAccountRouter with a synthetic client: no Telegram, no
real sessions, no production data.

Question they answer: after a failure, does a channel (or a single-account
install) stay blocked?

1. a transient failure is written with recheck_required and keeps `accessible`;
2. a restarted process reads that row and still selects the healthy account;
3. an unresolved partner is never preferred over a degraded healthy account;
4. a single-account install recovers after the cooldown without manual action;
5. a successful read clears only the in-process failure (the row waits for a probe);
6. a failure on one channel leaves the other channel of the same account usable;
7. a persistent failure (unresolved entity, denied access) keeps its cooldown.
"""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pg_helper import TEST_URL

if TEST_URL:                       # never let the store fall back to a real database
    os.environ["DATABASE_URL"] = TEST_URL

import pg_helper
from common.managed_sources import canonical_channel_id
from resolver.providers.telegram_account_store import (
    list_channel_access,
    set_channel_access,
    set_memory_only_mode,
    upsert_account,
)
from resolver.providers.telegram_router import TelegramAccountRouter

CHANNEL = canonical_channel_id("-1001234567890")
OTHER_CHANNEL = canonical_channel_id("-1009876543210")


async def _authorized(account_ids):
    return list(account_ids)


class FakeClock:
    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class SyntheticClient:
    """Minimal Telethon stand-in: the router only connects and leases it."""

    def is_connected(self) -> bool:
        return True

    async def connect(self) -> None:  # pragma: no cover - never needed
        return None


class RoutingPostgresTests(pg_helper.PgTestCase):
    def setUp(self) -> None:
        super().setUp()
        set_memory_only_mode(False)          # other suites switch the store to memory
        self.addCleanup(set_memory_only_mode, False)
        self.tmp = Path(tempfile.mkdtemp(prefix="routing-pg-"))
        self.addCleanup(
            lambda: [p.unlink(missing_ok=True) for p in self.tmp.glob("*")]
        )
        auth_patch = patch(
            "resolver.providers.telegram_router.authorized_account_ids", _authorized
        )
        auth_patch.start()
        self.addCleanup(auth_patch.stop)
        self.clock = FakeClock()

    def _account(self, account_id: str) -> str:
        path = self.tmp / f"{account_id}.session"
        path.write_bytes(b"synthetic-session")
        upsert_account(account_id, label=account_id, session_file=str(path), enabled=True)
        return str(path)

    def _router(self) -> TelegramAccountRouter:
        router = TelegramAccountRouter(clock=self.clock, max_leases_per_account=4)
        router._client_factory = lambda *args, **kwargs: SyntheticClient()
        return router

    def _access(self, account_id: str, channel: str = CHANNEL):
        rows = list_channel_access(account_id, channel)
        return rows[0] if rows else None

    async def _fail_lease(self, router, channel: str = CHANNEL) -> None:
        with self.assertRaises(Exception):
            async with router.channel_lease(channel):
                raise asyncio.TimeoutError("synthetic transfer timeout")

    async def _ok_lease(self, router, channel: str = CHANNEL) -> str:
        async with router.channel_lease(channel) as (account_id, _client):
            return account_id

    def test_transient_failure_writes_recheck_and_keeps_accessible(self) -> None:
        async def run():
            self._account("acc_a")
            set_channel_access("acc_a", CHANNEL, "accessible")
            router = self._router()
            await self._fail_lease(router)

            row = self._access("acc_a")
            self.assertIsNotNone(row, "the failure must reach the database")
            self.assertEqual(row.access_status, "accessible")
            self.assertTrue(row.recheck_required)
            self.assertNotEqual(row.reason_code, "")
            self.assertTrue(router._channel_failures, "in-process pair cooldown recorded")

        asyncio.run(run())

    def test_restart_reads_row_and_still_selects_the_healthy_account(self) -> None:
        async def run():
            self._account("acc_a")
            self._account("acc_b")
            set_channel_access("acc_a", CHANNEL, "accessible")
            set_channel_access("acc_b", CHANNEL, "unknown", reason_code="entity_unresolved")

            first = self._router()
            self.assertEqual(await first.select_eligible_account(CHANNEL), "acc_a")
            await self._fail_lease(first)

            restarted = self._router()        # a new process: no in-process memory
            self.assertTrue(
                restarted._pair_retry_allowed("acc_a", CHANNEL, self.clock()),
                "a restart must not inherit the cooldown",
            )
            self.assertEqual(
                await restarted.select_eligible_account(CHANNEL),
                "acc_a",
                "a recheck_required row is a warning, not a lifetime block",
            )

        asyncio.run(run())

    def test_best_tier_is_retried_instead_of_falling_through_to_unresolved(self) -> None:
        async def run():
            self._account("acc_a")
            self._account("acc_b")
            set_channel_access("acc_a", CHANNEL, "accessible")
            set_channel_access("acc_b", CHANNEL, "unknown", reason_code="entity_unresolved")
            router = self._router()
            await self._fail_lease(router)
            # acc_a is tier 1 (accessible with a recent failure) and still in its
            # short pair cooldown; acc_b is tier 4.  Dropping acc_a for the cooldown
            # would hand the Range to an account that cannot read the channel at all.
            self.assertEqual(await router.select_eligible_account(CHANNEL), "acc_a")

        asyncio.run(run())

    def test_single_account_recovers_after_the_cooldown(self) -> None:
        async def run():
            self._account("acc_a")
            set_channel_access("acc_a", CHANNEL, "accessible")
            router = self._router()
            await self._fail_lease(router)

            # the best (only) pair is retried once, then throttled for a few seconds
            self.assertEqual(await router.select_eligible_account(CHANNEL), "acc_a")
            with self.assertRaises(RuntimeError):
                await router.select_eligible_account(CHANNEL)

            self.clock.advance(31.0)          # TRANSIENT_FAILURE_RETRY_SECONDS
            self.assertEqual(await self._ok_lease(router), "acc_a")
            key = router._pair_key("acc_a", CHANNEL)
            self.assertNotIn(key, router._channel_failures)
            self.assertIn(key, router._channel_confirmed)

        asyncio.run(run())

    def test_failed_client_acquisition_does_not_hold_the_half_open_slot(self) -> None:
        async def run():
            self._account("acc_a")
            set_channel_access("acc_a", CHANNEL, "accessible")
            router = self._router()
            await self._fail_lease(router)
            self.clock.advance(31.0)

            # The half-open slot is taken by a request that dies before it reaches
            # Telegram (missing session / connect error).  It must be given back,
            # otherwise a single-account install refuses every request for 60 s.
            with patch.object(router, "get_client_for_account",
                              side_effect=RuntimeError("synthetic connect failure")):
                with self.assertRaises(RuntimeError):
                    await self._ok_lease(router)
            key = router._pair_key("acc_a", CHANNEL)
            self.assertNotIn(key, router._channel_retry_inflight)
            self.assertEqual(await router.select_eligible_account(CHANNEL), "acc_a")

        asyncio.run(run())

    def test_success_clears_memory_while_the_row_waits_for_a_probe(self) -> None:
        async def run():
            self._account("acc_a")
            set_channel_access("acc_a", CHANNEL, "accessible")
            router = self._router()
            await self._fail_lease(router)
            self.clock.advance(31.0)
            await self._ok_lease(router)

            row = self._access("acc_a")
            self.assertEqual(row.access_status, "accessible")
            # Documented behaviour: a stream does not rewrite the row; the existing
            # access probe does (probe_single_account_channel_access -> set_channel_access).
            self.assertTrue(row.recheck_required)

        asyncio.run(run())

    def test_failure_on_one_channel_leaves_the_other_channel_healthy(self) -> None:
        async def run():
            self._account("acc_a")
            set_channel_access("acc_a", CHANNEL, "accessible")
            set_channel_access("acc_a", OTHER_CHANNEL, "accessible")
            router = self._router()
            await self._fail_lease(router)

            # the cooled pair is retried once on the affected channel only ...
            self.assertEqual(await router.select_eligible_account(CHANNEL), "acc_a")
            with self.assertRaises(RuntimeError):
                await router.select_eligible_account(CHANNEL)
            # ... and the untouched channel keeps working throughout
            self.assertEqual(await router.select_eligible_account(OTHER_CHANNEL), "acc_a")
            self.assertEqual(await router.select_eligible_account(OTHER_CHANNEL), "acc_a")

        asyncio.run(run())

    def test_persistent_failures_keep_their_full_cooldown(self) -> None:
        async def run():
            self._account("acc_a")
            router = self._router()
            for kind, cooldown in (
                ("entity_unresolved", 300.0),
                ("no_access", 3600.0),   # CHANNEL_ACCESS_RECHECK_SECONDS
            ):
                with self.subTest(kind=kind):
                    router._channel_failures.clear()
                    router._channel_confirmed.clear()
                    router._channel_last_resort.clear()
                    router._record_pair_failure("acc_a", CHANNEL, kind, self.clock())
                    # A persistent condition must not be retried ahead of its
                    # cooldown, or bounded attempts turn into a request storm.
                    with self.assertRaises(RuntimeError):
                        await router.select_eligible_account(CHANNEL)
                    self.clock.advance(cooldown)
                    self.assertEqual(
                        await router.select_eligible_account(CHANNEL), "acc_a"
                    )
                    router.record_channel_success("acc_a", CHANNEL)

        asyncio.run(run())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
