"""Regression: background scheduler vs overlapping viewer sessions and stale leases.

Night2912 scanlimit.  The gates are driven by the real cross-process playback
ledger (a temp file plus a fake clock) instead of a stubbed ``playback_active``,
so the timeline itself is under test:

* several sessions overlap -> background work resumes only after the LAST viewer,
* a viewer disappears without saying stop -> the park is bounded by the lease TTL,
* a heartbeat loop that outlives its stream must not park background forever.

No database, no network, no media, no production cache path.
"""
from __future__ import annotations

import asyncio
import inspect as inspect_module
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from common import telegram_playback_activity as activity
from common import transfer_priority
from common.transfer_priority import PLAYBACK_DEFERRED_ACTIONS

LEASE_SECONDS = 20.0
GRACE_SECONDS = 2.0
WORKER_POLL_SECONDS = 2.0
BEAT_SECONDS = 5.0


class _Clock:
    """Single virtual clock for the ledger, the worker loop and its waits."""

    def __init__(self, now: float = 0.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, float(seconds))

    wait = sleep

    def monotonic(self) -> float:
        return self.now

    def time_module(self):
        return types.SimpleNamespace(monotonic=self.monotonic, sleep=self.sleep,
                                     time=lambda: self.now)


class _LedgerEnv:
    """Real playback ledger on a temp path (never the production cache file)."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="scanlimit-")
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "playbacks.json")

    def env(self, **extra):
        base = {
            "TELEGRAM_PLAYBACK_ACTIVITY_PATH": self.path,
            "TELEGRAM_PLAYBACK_LEASE_SECONDS": str(LEASE_SECONDS),
            "TELEGRAM_PLAYBACK_GRACE_SECONDS": str(GRACE_SECONDS),
            "PLAYBACK_PRIORITY_ENABLED": "true",
            "PLAYBACK_PRIORITY_POLL_SECONDS": "0.5",
            "PLAYBACK_PRIORITY_WORKER_POLL_SECONDS": str(WORKER_POLL_SECONDS),
            "BACKGROUND_RESOURCE_OPTIMIZATION_ENABLED": "true",
        }
        base.update(extra)
        return base

    def ledger(self) -> dict:
        try:
            return json.loads(Path(self.path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}


class ScanlimitTimelineTests(_LedgerEnv, unittest.TestCase):
    # -- pHash worker gate ---------------------------------------------------

    def _phash_cycles(self, events, limit, start=0.0, ready=None, probes=None):
        """Run resolver.phash_worker._run_cycle once per cycle against the real ledger.

        ``ready`` is the resolver readiness answer (default: always ready), sampled in
        virtual seconds.  The probe is stubbed at its single call site, the
        ``phash_worker`` module attribute that ``_run_cycle`` reads: leaving the real
        ``_resolver_ready`` in place would make the timeline depend on whatever happens
        to listen on the machine's port 8090 instead of on the gate under test.
        ``probes``, when given, collects the virtual time of every gate consultation.

        Returns (claim_times, recovery_times) in virtual seconds.
        """
        from resolver import phash_worker

        clock = _Clock(start)
        queue = MagicMock()
        queue.claim_next.return_value = None
        claims: list[float] = []
        recoveries: list[float] = []
        open_handles: dict[str, str] = {}
        last_beat: dict[str, float] = {}
        pending = sorted(events)

        def _gate() -> bool:
            if probes is not None:
                probes.append(round(clock.now, 2))
            return True if ready is None else bool(ready(clock.now))

        class _Leader:
            def execute(self, _sql):
                return type("_R", (), {"fetchone": lambda self: (1,)})()

        with patch.dict(os.environ, self.env(), clear=False), \
                patch.object(phash_worker, "phash_jobs", queue), \
                patch.object(phash_worker, "_stop", clock), \
                patch.object(phash_worker, "_resolver_ready", _gate), \
                patch.object(phash_worker, "_requeue_expired_leases",
                             lambda: recoveries.append(round(clock.now, 2))), \
                patch.object(phash_worker, "DB_URL", "db"), \
                patch.object(phash_worker, "time", clock.time_module()), \
                patch.object(transfer_priority, "time", clock.time_module()), \
                patch.object(activity, "_now", clock):
            cycles = 0
            while clock.now <= limit and cycles < 400:
                while pending and pending[0][0] <= clock.now:
                    pending.pop(0)[1](clock, open_handles, last_beat)
                for name, handle in list(open_handles.items()):
                    if clock.now - last_beat[name] >= BEAT_SECONDS:   # proxy heartbeat
                        last_beat[name] = clock.now
                        activity.refresh_playback(handle)
                before = queue.claim_next.call_count
                phash_worker._run_cycle(_Leader(), clock.now - 10.0, None)
                if queue.claim_next.call_count > before:
                    claims.append(round(clock.now, 2))
                cycles += 1
        return claims, recoveries

    @staticmethod
    def _open(name):
        def _event(clock, open_handles, last_beat):
            open_handles[name] = activity.begin_playback()
            last_beat[name] = clock.now

        return _event

    @staticmethod
    def _stop(name):
        def _event(_clock, open_handles, last_beat):
            activity.end_playback(open_handles.pop(name))
            last_beat.pop(name, None)

        return _event

    def _disconnect(self, name, sink):
        """The connection died: heartbeats stop and no end_playback ever lands."""
        def _event(clock, open_handles, last_beat):
            handle = open_handles.pop(name, None)
            last_beat.pop(name, None)
            if handle is not None:
                sink["left"] = clock.now
                sink["expiry"] = self.ledger()[handle]

        return _event

    def test_claims_resume_only_after_the_last_overlapping_viewer(self):
        # A stops at 10 while B is still watching until 30: the gate may open on
        # the LAST viewer plus its grace, never on the first stop.
        claims, recoveries = self._phash_cycles(
            [
                (0, self._open("A")), (6, self._open("B")),
                (10, self._stop("A")), (30, self._stop("B")),
            ], limit=60.0)
        self.assertTrue(claims)
        last_viewer_grace = 30.0 + GRACE_SECONDS
        self.assertGreaterEqual(min(claims), last_viewer_grace)
        self.assertLessEqual(min(claims), last_viewer_grace + 2 * WORKER_POLL_SECONDS)
        # Expired job leases stay untouched while a viewer is active and are
        # recovered by the first cycle that may touch the queue again.
        self.assertTrue(recoveries)
        self.assertGreaterEqual(min(recoveries), 32.0)
        self.assertLess(min(recoveries), min(claims) + WORKER_POLL_SECONDS)

    def test_park_after_a_hard_disconnect_is_bounded_by_the_lease_ttl(self):
        ghost = {}
        claims, _recoveries = self._phash_cycles(
            [
                (0, self._open("A")), (6, self._open("B")),
                (8, self._stop("B")), (12, self._disconnect("A", ghost)),
            ], limit=90.0)
        self.assertTrue(claims)
        first = min(claims)
        # The stale lease is the only thing left holding the gate, and it is worth
        # no more than one lease TTL after the client vanished.
        self.assertLessEqual(ghost["expiry"] - ghost["left"], LEASE_SECONDS)
        self.assertGreaterEqual(first, ghost["expiry"])
        self.assertLessEqual(first, ghost["expiry"] + WORKER_POLL_SECONDS)
        clock = _Clock(ghost["expiry"] + LEASE_SECONDS)
        with patch.dict(os.environ, self.env(), clear=False), patch.object(activity, "_now", clock):
            self.assertFalse(activity.has_active_playback())
            stale = self.ledger()
            extra = activity.begin_playback()      # the next write prunes stale rows
            activity.end_playback(extra)
            self.assertNotIn(next(iter(stale)), self.ledger())

    def test_an_unready_resolver_parks_claims_until_it_becomes_ready(self):
        """The readiness gate, not a live service, decides when the queue may be touched."""
        probes: list[float] = []
        claims, recoveries = self._phash_cycles(
            [], limit=40.0, ready=lambda now: now >= 20.0, probes=probes)

        self.assertTrue(probes, "every cycle must consult the readiness gate")
        self.assertTrue([t for t in probes if t < 20.0],
                        "the not-ready window must actually be sampled")
        self.assertEqual([t for t in claims if t < 20.0], [],
                         "an unready resolver must not be handed a job lease")
        self.assertTrue(claims, "the queue must resume on its own once the resolver is ready")
        self.assertGreaterEqual(min(claims), 20.0)
        self.assertLess(min(claims), 20.0 + 2 * WORKER_POLL_SECONDS)
        # Expired leases are recovered ahead of the readiness gate: a resolver that is
        # not ready must not leave the queue stuck in leased state.
        self.assertTrue([t for t in recoveries if t < 20.0],
                        "lease recovery must run while the resolver is not ready")

    def test_a_claimed_job_is_processed_once_and_the_cycle_returns(self):
        """A ready resolver lets the claim through and the cycle finishes the handoff."""
        from resolver import phash_worker

        clock = _Clock()
        job = {"id": 11, "attempts": 1}
        processed: list[int] = []
        queue = MagicMock()
        queue.claim_next.side_effect = lambda *_a, **_k: job if not processed else None

        class _Leader:
            def execute(self, _sql):
                return type("_R", (), {"fetchone": lambda self: (1,)})()

        with patch.dict(os.environ, self.env(), clear=False), \
                patch.object(phash_worker, "phash_jobs", queue), \
                patch.object(phash_worker, "_stop", clock), \
                patch.object(phash_worker, "_requeue_expired_leases", lambda: None), \
                patch.object(phash_worker, "DB_URL", "db"), \
                patch.object(phash_worker, "time", clock.time_module()), \
                patch.object(phash_worker, "_process",
                             lambda claimed, _leader: processed.append(claimed["id"])), \
                patch.object(phash_worker, "_resolver_ready", return_value=True):
            last_recovery = phash_worker._run_cycle(_Leader(), -10.0, None)
            phash_worker._run_cycle(_Leader(), last_recovery, None)

        self.assertEqual(processed, [11], "the claimed job must be completed exactly once")
        self.assertEqual(queue.claim_next.call_count, 2,
                         "an empty queue must not park the claim path")
        self.assertEqual(last_recovery, 0.0)

    # -- heartbeat loop ownership -------------------------------------------

    def test_orphaned_heartbeat_stops_renewing_after_the_client_leaves(self):
        """A renewal loop that outlived its stream must release playback priority."""
        from resolver.telegram_proxy import TelegramProxyServices, _heartbeat_loop

        services = TelegramProxyServices(
            get_provider=None, parse_range_request=None,
            asyncio=asyncio, inspect=inspect_module,
        )
        disconnect = asyncio.Event()
        seen = {}

        async def scenario():
            with patch.dict(os.environ, self.env(TELEGRAM_PLAYBACK_GRACE_SECONDS="0",
                                                TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS="0.05"),
                            clear=False):
                handle = activity.begin_playback()
                task = asyncio.create_task(_heartbeat_loop(
                    services, handle, disconnect_event=disconnect))
                await asyncio.sleep(0.18)
                seen["streaming"] = activity.has_active_playback()
                disconnect.set()                   # client gone; no cleanup runs at all
                await asyncio.wait_for(task, timeout=2.0)
                seen["after"] = activity.has_active_playback()
                return seen

        result = asyncio.run(scenario())
        self.assertTrue(result["streaming"], "a streaming client must hold the lease")
        self.assertFalse(result["after"],
                         "an abandoned stream must give playback priority back by itself")

    # -- sync durable jobs ----------------------------------------------------

    def test_sync_claim_pass_yields_only_while_a_viewer_holds_a_lease(self):
        import sync.duplicate_job_worker as worker

        clock = _Clock(1_000.0)
        excluded: list[tuple[str, ...]] = []
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = None
        services = MagicMock()
        services.resource_governor = None

        def fake_claim(_conn, _actions, _deferred, _services, excluded_actions=()):
            excluded.append(tuple(sorted(excluded_actions)))
            return None

        with patch.dict(os.environ, self.env(), clear=False), \
                patch.object(worker, "_claim_next_job", fake_claim), \
                patch.object(activity, "_now", clock):
            a = activity.begin_playback()
            b = activity.begin_playback()
            worker.process_video_duplicate_jobs_locked(conn, Path(self._tmp.name), services)
            activity.end_playback(a)
            clock.now += 1.0                       # B still streams inside its grace
            worker.process_video_duplicate_jobs_locked(conn, Path(self._tmp.name), services)
            activity.end_playback(b)
            clock.now += GRACE_SECONDS + 1.0       # nobody watching any more
            worker.process_video_duplicate_jobs_locked(conn, Path(self._tmp.name), services)
        deferred = tuple(sorted(PLAYBACK_DEFERRED_ACTIONS))
        self.assertEqual(excluded[0], deferred)
        self.assertEqual(excluded[1], deferred)
        self.assertEqual(excluded[2], ())

    # -- prewarm turn --------------------------------------------------------

    def test_prewarm_turn_is_grace_after_stop_and_ttl_after_disconnect(self):
        from resolver import playback_prewarm

        clock = _Clock()
        waited = {"s": 0.0}

        async def fake_sleep(seconds):
            waited["s"] += seconds
            clock.now += seconds

        def wait_for_turn(kind):
            with patch.dict(os.environ, self.env(), clear=False), \
                    patch.object(activity, "_now", clock), \
                    patch.object(transfer_priority, "time", clock.time_module()), \
                    patch.object(transfer_priority.asyncio, "sleep", fake_sleep):
                handle = activity.begin_playback()
                if kind == "stop":
                    activity.end_playback(handle)
                waited["s"] = 0.0
                asyncio.run(playback_prewarm._wait_for_playback_turn())
            return waited["s"]

        stopped = wait_for_turn("stop")
        self.assertGreaterEqual(stopped, GRACE_SECONDS)
        self.assertLess(stopped, GRACE_SECONDS + BEAT_SECONDS)

        parked = wait_for_turn("ghost")
        self.assertGreaterEqual(parked, LEASE_SECONDS - 1.0)
        self.assertLessEqual(parked, LEASE_SECONDS + WORKER_POLL_SECONDS)


class _StalledProvider:
    """Streams one block, then blocks forever: the client is the only thing that ends."""

    def __init__(self):
        self.closed = False

    def is_channel_authorized(self, _channel_ref):
        return True

    async def file_size(self, _ref):
        return 4096

    async def download_range(self, _ref, _offset, _length):
        provider = self

        async def gen():
            try:
                yield b"x" * 1024
                await asyncio.Event().wait()
            finally:
                provider.closed = True

        return gen()


class _QueueReceive:
    def __init__(self):
        self.queue = asyncio.Queue()

    async def __call__(self):
        return await self.queue.get()


async def _wait_until(predicate, timeout: float = 2.0, interval: float = 0.05) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while predicate():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(interval)
    return True


def _heartbeat_tasks() -> list:
    return [t for t in asyncio.all_tasks()
            if "_heartbeat_loop" in getattr(t.get_coro(), "__qualname__", "")]


class AbandonedPlaybackLeaseTests(_LedgerEnv, unittest.IsolatedAsyncioTestCase):
    """The lease must die with the connection even when no response cleanup runs.

    A client that vanishes right after the route returned never reaches
    ``_tg_gen``'s finally nor the response background task, so the only owner of
    the playback lease is the heartbeat loop itself.
    """

    async def test_abandoned_response_releases_playback_priority(self):
        from resolver.proxy_utils import _parse_range_request
        from resolver.telegram_proxy import TelegramProxyServices, proxy_telegram_response

        provider = _StalledProvider()
        receive = _QueueReceive()
        services = TelegramProxyServices(
            get_provider=lambda _name: provider, parse_range_request=_parse_range_request,
            asyncio=asyncio, inspect=inspect_module, transfer_role="playback")
        request = types.SimpleNamespace(
            method="GET", headers={"range": "bytes=0-"},
            client=types.SimpleNamespace(host="192.168.1.50"), receive=receive,
            state=types.SimpleNamespace())
        with patch.dict(os.environ, self.env(TELEGRAM_PLAYBACK_GRACE_SECONDS="0",
                                             TELEGRAM_PLAYBACK_HEARTBEAT_SECONDS="0.05"),
                        clear=False):
            response = await proxy_telegram_response(request, "tg://testchan:1:doc",
                                                     services=services)
            self.assertTrue(activity.has_active_playback(),
                            "an open stream must hold playback priority")
            del response                                  # the ASGI app is never reached
            await receive.queue.put({"type": "http.disconnect"})
            # Retirement is a ledger write from a worker thread and the heartbeat task is
            # created inside the response generator, so neither "the lease is gone" nor "no
            # task is left" is true at a single instant: sampling one first and the other
            # right after it races them and passes or fails on scheduling. Let both settle
            # against the deadline, then pin each property separately.
            await _wait_until(lambda: _heartbeat_tasks() or activity.has_active_playback())
            self.assertEqual(_heartbeat_tasks(), [],
                            "the heartbeat loop must end with its stream")
            self.assertFalse(activity.has_active_playback(),
                            "a lease renewed by a stream nobody owns parks every "
                            "background queue indefinitely")
            for task in asyncio.all_tasks():
                if task is not asyncio.current_task():
                    task.cancel()


if __name__ == "__main__":
    unittest.main()
