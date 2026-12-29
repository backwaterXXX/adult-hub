"""B1 from the rc835 review: a retried range block paid for one attempt only.

``_budgeted_length`` reserved the block once and ``_download_block`` then looped
``_stream_block`` up to ``PHASH_BLOCK_ATTEMPTS`` times, so a stalled or truncated
connection could put two or three blocks on the wire against a single
reservation - outside the daily cap, outside the rate limit, and outside the
playback yield that the first attempt honours. Every test here pins the rule the
fix restores: one reservation per network attempt, charged before the socket is
opened, with no attempt (and no charge) after a refusal.

No database and no shared ledger: the reservation is either recorded by the
harness fake or written under the test's own temporary directory.
"""

import contextlib
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from common import range_probe, telegram_transfer_budget, transfer_priority
from test_video_fingerprints_serving import (
    FakeLedger,
    FakeResolver,
    FakeResponse,
    FingerprintHarness,
    PREFETCH,
)

TRUNCATED = 16


class ScriptedResolver(FakeResolver):
    """Answers each GET from a script, so a test can name what attempt two does."""

    def __init__(self):
        super().__init__()
        self.script = []
        self.gets = 0

    def stream(self, method, url, headers=None, timeout=None):
        if method == "HEAD":
            return super().stream(method, url, headers=headers, timeout=timeout)
        action = self.script[0] if self.script else "ok"
        if self.script:
            self.script.pop(0)
        self.gets += 1
        self.drop_bytes = TRUNCATED if action == "short" else 0
        if action == "drop":
            raise OSError("resolver dropped the connection")
        if action == "boom":
            self.status_code = 404
            response = super().stream(method, url, headers=headers, timeout=timeout)
            self.status_code = 206
            return response
        if action == "defer":
            return FakeResponse(425, transfer_priority.deferred_http_headers("playback"), [])
        return super().stream(method, url, headers=headers, timeout=timeout)


class AttemptCharges(FingerprintHarness):
    """One gateway attempt = one charge, before the bytes move."""

    def setUp(self):
        super().setUp()
        self.resolver = ScriptedResolver()
        self.module.httpx = self.resolver
        self.refunds = []
        self.module.refund_telegram_fingerprint_bytes = (
            lambda byte_count, **kwargs: self.refunds.append(int(byte_count)))
        # Nothing in this file may create or move the real shared ledger.
        self.stack.enter_context(patch.dict(os.environ, {
            "TELEGRAM_FINGERPRINT_USAGE_PATH": str(self.root / "shared-ledger.json")}))

    def fetch_once(self, *script, attempts=3, **kwargs):
        """Fetch one aligned block with a scripted resolver; returns (charges, attempts sent)."""
        self.resolver.script = list(script)
        with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": str(attempts)}):
            with contextlib.suppress(Exception):
                self.cached_budget(**kwargs).fetch(0, 31)
        return ([charge[0] for charge in self.ledger.charges], self.resolver.gets)

    def probe_totals(self, *script, attempts=3, **kwargs):
        self.resolver.script = list(script)
        with self.probe_env():
            with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": str(attempts)}):
                with contextlib.suppress(Exception):
                    self.cached_budget(**kwargs).fetch(0, 31)
        events = self.events()
        return (range_probe.summarize(events)["totals"],
                [event["k"] for event in events if event["k"] in ("resv", "net", "refund")])

    def probe_env(self, **extra):
        env = {range_probe.ENV_ENABLED: "1", range_probe.ENV_DIR: str(self.root / "probe")}
        env.update(extra)
        return patch.dict(os.environ, env)

    def events(self):
        events, stats = range_probe.read_events([str(self.root / "probe")])
        assert stats["bad_lines"] == 0, stats
        return events

    def use_real_ledger(self, **environ):
        """Swap the fake for the shared ledger, confined to this test's directory."""
        env = {"TELEGRAM_FINGERPRINT_MAX_BYTES_PER_SECOND": str(64 * PREFETCH)}
        env.update(environ)
        self.stack.enter_context(patch.dict(os.environ, env))
        self.module.reserve_telegram_fingerprint_bytes = (
            telegram_transfer_budget.reserve_telegram_fingerprint_bytes)
        self.ledger = FakeLedger()
        return Path(os.environ["TELEGRAM_FINGERPRINT_USAGE_PATH"])

    def read_ledger(self, path):
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)


class TestEveryAttemptIsCharged(AttemptCharges):
    def test_a_truncated_block_pays_for_the_retry_that_puts_bytes_on_the_wire(self):
        charges, ranges = self.fetch_once("short", "short", attempts=2)

        self.assertEqual(ranges, 2, "the truncated block is retried once")
        self.assertEqual(charges, [PREFETCH, PREFETCH],
                         "the retry moved bytes the first reservation never covered")

    def test_a_dropped_connection_pays_for_the_retry_that_reopens_it(self):
        charges, ranges = self.fetch_once("drop", "ok", attempts=2)

        self.assertEqual(ranges, 2, "the retry reopened the socket the drop closed")
        self.assertEqual(charges, [PREFETCH, PREFETCH])
        self.assertEqual(self.refunds, [], "a failed attempt keeps its charge on purpose")

    def test_the_attempt_cap_is_also_the_charge_cap(self):
        charges, ranges = self.fetch_once("short", "short", "short", attempts=3)

        self.assertEqual(ranges, 3)
        self.assertEqual(charges, [PREFETCH] * 3)
        self.assertEqual(self.time.sleeps, [1.0, 2.0], "the backoff itself is unchanged")

    def test_a_non_retryable_refusal_reserves_no_attempt_that_will_not_run(self):
        charges, ranges = self.fetch_once("boom")

        self.assertEqual(ranges, 1)
        self.assertEqual(charges, [PREFETCH], "giving up must not reserve a retry")

    def test_a_completed_retry_is_not_charged_again_by_the_next_read(self):
        self.resolver.script = ["short", "ok"]
        with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": "2"}):
            _end, data = self.cached_budget().fetch(0, 31)

        self.assertEqual(len(data), 32, "the block still recovers on the second attempt")
        self.assertEqual(self.resolver.gets, 2)
        self.assertEqual([charge[0] for charge in self.ledger.charges], [PREFETCH, PREFETCH])

        again = self.cached_budget()
        again.fetch(0, 31)

        self.assertEqual([charge[0] for charge in self.ledger.charges], [PREFETCH, PREFETCH],
                         "a warm resume reads the cache and pays nothing twice")


class TestRefusalStopsTheNetwork(AttemptCharges):
    def test_a_job_budget_that_refuses_the_retry_refuses_the_socket_too(self):
        charges, ranges = self.fetch_once("short", "short", attempts=3, budget=PREFETCH)

        self.assertEqual(ranges, 1, "no network after a refusal")
        self.assertEqual(charges, [PREFETCH])

    def test_a_refused_retry_is_reported_as_the_budget_it_hit(self):
        self.resolver.script = ["short", "short"]
        with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": "2"}):
            with self.assertRaisesRegex(self.module.FingerprintBudgetExceeded,
                                         "budget exhausted"):
                self.cached_budget(budget=PREFETCH).fetch(0, 31)

    def test_a_daily_cap_that_refuses_the_retry_refuses_the_socket_too(self):
        ledger = self.use_real_ledger(
            TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET=str(PREFETCH + TRUNCATED))

        charges_before = self.ledger.charges
        self.resolver.script = ["short", "short"]
        with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": "2"}):
            with self.assertRaises(telegram_transfer_budget.DailyTelegramTransferBudgetExceeded):
                self.cached_budget().fetch(0, 31)

        self.assertEqual(charges_before, [], "the real ledger replaced the fake")
        self.assertEqual(self.resolver.gets, 1, "no network after a refusal")
        self.assertEqual(self.read_ledger(ledger)["bytes_reserved"], PREFETCH)


class TestPlaybackPrioritySurvives(AttemptCharges):
    def test_playback_that_returns_mid_block_yields_before_the_retry_is_paid_for(self):
        # The viewer re-enters after the first attempt: the retry must not book
        # traffic it is never allowed to send.
        self.stack.enter_context(patch.object(transfer_priority, "playback_active",
                                              lambda: self.resolver.gets >= 1))
        charges, ranges = self.fetch_once("short", "ok", attempts=2)

        self.assertEqual(ranges, 1, "the deferred attempt never reached the resolver")
        self.assertEqual(charges, [PREFETCH], "only the attempt that moved bytes is charged")
        self.assertEqual(self.refunds, [], "the truncated attempt keeps its charge")

    def test_a_deferred_retry_gives_its_own_charge_back(self):
        charges, ranges = self.fetch_once("short", "defer", attempts=2)

        self.assertEqual(ranges, 2)
        self.assertEqual(charges, [PREFETCH, PREFETCH])
        self.assertEqual(self.refunds, [PREFETCH], "the 425 carried no media bytes")

    def test_a_yield_and_its_resume_charge_the_attempt_that_ran_and_not_the_one_that_did(self):
        self.stack.enter_context(patch.object(transfer_priority, "playback_active",
                                              lambda: self.resolver.gets >= 1))
        self.resolver.script = ["short"]
        with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": "2"}):
            with self.assertRaises(self.module.PlaybackDeferred):
                self.cached_budget().fetch(0, 31)
        yielded = [charge[0] for charge in self.ledger.charges]

        with patch.object(transfer_priority, "playback_active", lambda: False):
            self.resolver.script = ["ok"]
            with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": "2"}):
                _end, data = self.cached_budget().fetch(0, 31)

        self.assertEqual(yielded, [PREFETCH], "the deferred attempt was never booked")
        self.assertEqual(len(data), 32, "the job resumes and finishes the block")
        self.assertEqual(self.resolver.gets, 2, "one attempt per fetch, none spent on the yield")
        self.assertEqual([charge[0] for charge in self.ledger.charges], [PREFETCH, PREFETCH],
                         "the resume pays for its own attempt, not twice for the first")


class TestReportedStatistics(AttemptCharges):
    def test_the_probe_books_one_reservation_per_http_attempt(self):
        totals, kinds = self.probe_totals("short", "short", attempts=2)

        self.assertEqual(kinds, ["resv", "net", "resv", "net"])
        self.assertEqual(totals["reserved_bytes"], 2 * PREFETCH)
        self.assertEqual(totals["received_http_bytes"], 2 * (PREFETCH - TRUNCATED))
        self.assertEqual(totals["http_responses"], 2)

    def test_the_shared_ledger_grows_by_every_attempt(self):
        ledger = self.use_real_ledger()
        before = self.read_ledger(ledger) if ledger.exists() else {"bytes_reserved": 0,
                                                                  "next_allowed_at": 0.0}
        self.resolver.script = ["short", "short"]
        with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": "2"}):
            with contextlib.suppress(Exception):
                self.cached_budget().fetch(0, 31)

        state = self.read_ledger(ledger)
        self.assertEqual(state["bytes_reserved"], before["bytes_reserved"] + 2 * PREFETCH,
                         "both attempts are charged against the daily cap")
        self.assertGreater(state["next_allowed_at"], before["next_allowed_at"],
                           "the retry waits behind the rate limit like any other transfer")

    def test_the_real_ledger_still_refuses_a_third_attempt_at_the_cap(self):
        ledger = self.use_real_ledger(
            TELEGRAM_FINGERPRINT_DAILY_BYTE_BUDGET=str(2 * PREFETCH + TRUNCATED))
        self.resolver.script = ["short", "short", "short"]
        with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": "3"}):
            with self.assertRaises(telegram_transfer_budget.DailyTelegramTransferBudgetExceeded):
                self.cached_budget().fetch(0, 31)

        self.assertEqual(self.resolver.gets, 2)
        self.assertEqual(self.read_ledger(ledger)["bytes_reserved"], 2 * PREFETCH)


if __name__ == "__main__":
    unittest.main()
