"""STARTP95: split a slow play / film-change first byte into phases instead of guessing.

The evening soak (docs/local/eff2812.EJMm7Lvv/buffer-result.md) put a ~1.27 s tail on play
and switch rather than on seek, and the number could not say *why*: time-to-first-byte was
one scalar.  This test measures the same wait at the two seams that own it and reports which
phase it landed in:

    setup | queue | source (account, lease, entity, message, size probe) | retry | read | deliver

Two levels, both on the shipped backend:

* ``StreamPhaseTest`` drives the real ``ParallelTelegramStreamManager`` with production
  knobs and a fake wire that charges a modelled link rate per block.
* ``RoutePhaseTest`` drives the real HTTP play route
  (``proxy_telegram_response`` -> ``_probe_total_size`` -> ``_open_download`` ->
  ``_open_first_chunk``) with the real ``TelegramProvider``, the real entity/message/
  size caches, the real stream manager and the real block downloader.  Only the MTProto
  client is doubled, with a modelled link rate and modelled metadata round trips.

Nothing here reads real media or a database (``DATABASE_URL`` is empty), nothing
prefetches, and the only bytes counted are the ones the backend itself asked for.  The
buffer hysteresis flag is pinned to its shipped default: the tail it can produce belongs
to the buffer-plan task, and the A/B/A evidence for that is in this task's report.

    .venv/bin/python -B -m unittest tests.test_playback_startp95_phases -v
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import sys
import time
import types
import unittest
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "")
os.environ.setdefault(
    "CONFIG_PATH", str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"))
os.environ.setdefault("PLAYBACK_PRIORITY_ENABLED", "true")
os.environ.setdefault("TELEGRAM_PARALLEL_STREAM_ENABLED", "true")
# Hysteresis is deliberately left exactly as it ships; this test must keep passing when the
# flag's default flips, because it attributes the wait rather than asserting one behaviour.
os.environ.setdefault("PLAYBACK_BUFFER_HYSTERESIS_ENABLED", "false")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# A served backend has the provider package imported long before the first download; without
# this the manager's lazy `import resolver.providers.telegram_retry` on the first resume lands
# inside the measured `retry` window as ~0.2 s of harness cold import.
import resolver.providers.telegram
import resolver.telegram_proxy  # noqa: F401
from resolver.telegram_stream import ParallelTelegramStreamManager

BLOCK = 65536                     # 64 KiB blocks: same shape as production, faster test
RATE = 16 << 20                   # 16 MiB/s modelled link -> one block is ~4 ms
TOTAL = 16 * BLOCK
PARTIAL = BLOCK // 2              # bytes a dropped read may already have pulled
RTT_ENTITY = 0.06                 # modelled get_entity round trip
RTT_MESSAGE = 0.08                # modelled get_messages round trip

# Big enough that any production-sized block can be handed back without a rebuild: 1 MiB of
# deterministic content, sliced (memcpy only) inside the measured window.
_DATA = (bytes(range(256)) * 4096)


def _payload(offset: int, length: int) -> bytes:
    rot = (offset * 7 + 3) % 256
    return _DATA[rot:rot + length] if rot + length <= len(_DATA) else (_DATA + _DATA)[rot:rot + length]


class FakeWire:
    """Modelled MTProto read: one charged transfer per block, faults on demand.

    The manager calls ``fetch(offset, length)`` per block attempt, so this object is that
    call and it books one attempt record per call.  Nothing is returned that the backend did
    not ask for, and a faulted attempt pulls its whole block again on the next try.
    """

    def __init__(self, faults_per_request: int = 0, hang_per_request: int = 0,
                 hang_seconds: float = 0.0) -> None:
        self.faults_per_request = faults_per_request
        self.hang_per_request = hang_per_request
        self.hang_seconds = hang_seconds
        self.bytes_out = 0
        self.attempts: list[dict] = []

    async def __call__(self, offset: int, length: int) -> bytes:
        blk = offset // BLOCK
        prior = sum(1 for a in self.attempts if a["blk"] == blk)
        rec = {"off": offset, "blk": blk, "len": length, "bytes": 0,
               "failed": False, "t_start": time.monotonic()}
        self.attempts.append(rec)
        try:
            if prior < self.hang_per_request:
                # Third shape: the read stalls instead of dying.  No byte arrives, the manager
                # cuts the attempt at download_timeout_seconds, and the resume restarts the
                # block - so the wait is timeout + backoff with zero wasted transfer.
                await asyncio.sleep(self.hang_seconds)
                raise AssertionError("test: hang outlasted the download timeout")
            if prior < self.faults_per_request:
                # Two shapes a dropped connection takes: it can die before any byte
                # arrives, or partway through the block. The partway shape is the
                # expensive one, because a resumed attempt re-reads from block start.
                await asyncio.sleep(PARTIAL / RATE)
                self.bytes_out += PARTIAL
                rec["bytes"] = PARTIAL
                raise ConnectionResetError("test: upstream dropped")
            await asyncio.sleep(length / RATE)
            self.bytes_out += length
            rec["bytes"] = length
            return _payload(offset, length)
        except BaseException:
            rec["failed"] = True
            raise
        finally:
            rec["t_end"] = time.monotonic()

class RecordingManager(ParallelTelegramStreamManager):
    """The shipped manager, with the two timestamps the phase split needs."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.demand_attached: dict[tuple, float] = {}

    def _attach_demand_locked(self, key, job_key, cur_blk, *a, **k):
        job = super()._attach_demand_locked(key, job_key, cur_blk, *a, **k)
        if job is not None:
            # Last attach wins: a block can be demanded again after it leaves the cache.
            self.demand_attached[(key, cur_blk)] = time.monotonic()
        return job


def production_manager(**over) -> RecordingManager:
    """Manager sized like the deployment (3/6 workers, 32 MiB read-ahead, 128 MiB cache)."""
    kw = {"workers": 3, "global_workers": 6, "block_size": BLOCK,
          "read_ahead_bytes": 32 * BLOCK, "max_cache_bytes": 128 * BLOCK,
          "cache_ttl_seconds": 300, "download_timeout_seconds": 30.0,
          "timeout_retries": 1, "error_retries": 2,
          "block_resume_budget_seconds": 60.0, "demand_wait_deadline_seconds": 120.0}
    kw.update(over)
    return RecordingManager(**kw)


async def split_first_byte(mgr: RecordingManager, wire: FakeWire, key: str,
                           offset: int, sid: str) -> dict:
    """Wait for one first chunk and attribute the whole wait to phases."""
    blk = offset // BLOCK
    attempts_before = len(wire.attempts)
    bytes_before = wire.bytes_out
    gen = mgr.stream(key, offset, BLOCK, TOTAL, wire, job_key=f"p:{key}",
                     account_id="acct-test", bitrate_bps=2_000_000,
                     playback_session_id=sid)
    it = gen.__aiter__()
    t_open = time.monotonic()
    try:
        await it.__anext__()
    finally:
        t_first = time.monotonic()
    mine = [a for a in wire.attempts[attempts_before:] if a["blk"] == blk]
    landed = [a for a in mine if not a["failed"]]
    delivering = landed[0] if landed else None
    cached = delivering is None
    retry = 0.0
    for prev, nxt in zip(mine, mine[1:]):
        retry += prev["t_end"] - prev["t_start"]           # pulled, then dropped
        retry += max(0.0, nxt["t_start"] - prev["t_end"])   # backoff + re-dispatch
    attached = mgr.demand_attached.get((key, blk))
    t_job = attached if attached is not None and attached >= t_open else t_first
    queue = (t_first - t_job) if cached else (mine[0]["t_start"] - t_job)
    row = {
        "ttfb": t_first - t_open,
        "setup": t_job - t_open,
        "queue": max(0.0, queue),
        "retry": retry,
        "read": 0.0 if cached else delivering["t_end"] - delivering["t_start"],
        "deliver": 0.0 if cached else t_first - delivering["t_end"],
        "attempts": len(mine),
        "cached": cached,
        # Wire cost of the wait: bytes the wire moved (including what a dropped attempt
        # wasted) and the request volume a full-block resume re-asks for.
        "bytes_pre": wire.bytes_out - bytes_before,
        "bytes_dropped": sum(a["bytes"] for a in mine if a["failed"]),
        "bytes_refetch": sum(a["len"] for a in mine[1:]),
    }
    await gen.aclose()
    return row


class StreamPhaseTest(unittest.IsolatedAsyncioTestCase):
    """Queue, retry and read at the stream-manager seam, on production knobs."""

    async def test_cold_start_first_byte_is_the_block_read(self):
        mgr = production_manager()
        self.addCleanup(mgr.close)
        wire = FakeWire()
        rows = [await split_first_byte(mgr, wire, f"tg:t:cold{i}", 0, f"s-cold{i}")
                for i in range(3)]
        for row in rows:
            self.assertFalse(row["cached"])
            self.assertEqual(row["attempts"], 1)
            self.assertLess(row["setup"], 0.02, row)
            self.assertLess(row["queue"], 0.02, row)
            self.assertEqual(row["retry"], 0.0, row)
            self.assertLess(row["deliver"], 0.02, row)
            self.assertAlmostEqual(row["read"], BLOCK / RATE, delta=0.02, msg=str(row))
            self.assertEqual(row["bytes_pre"], BLOCK, row)
            # The phases must add up to the wait, or the split is lying.
            phases = sum(row[k] for k in ("setup", "queue", "retry", "read", "deliver"))
            self.assertAlmostEqual(phases, row["ttfb"], delta=0.02, msg=str(row))

    async def test_warm_start_is_a_cache_hit_with_no_transfer(self):
        mgr = production_manager()
        self.addCleanup(mgr.close)
        wire = FakeWire()
        cold = await split_first_byte(mgr, wire, "tg:t:warm", 0, "s-warm-1")
        warm = await split_first_byte(mgr, wire, "tg:t:warm", 0, "s-warm-2")
        self.assertFalse(cold["cached"])
        self.assertTrue(warm["cached"], warm)
        self.assertEqual(warm["bytes_pre"], 0, warm)
        self.assertLess(warm["ttfb"], cold["ttfb"] / 4, f"cold={cold} warm={warm}")

    async def test_film_change_is_not_queued_behind_live_streams(self):
        mgr = production_manager(workers=3, global_workers=6)
        self.addCleanup(mgr.close)
        wire = FakeWire()

        async def pump(idx: int) -> None:
            gen = mgr.stream(f"tg:t:bg{idx}", 0, None, TOTAL, wire,
                             job_key=f"p:bg{idx}", account_id="acct-test",
                             bitrate_bps=2_000_000, playback_session_id=f"s-bg{idx}")
            with contextlib.suppress(asyncio.CancelledError, Exception):
                async for _ in gen:
                    await asyncio.sleep(0)
            await gen.aclose()

        busy = [asyncio.create_task(pump(i)) for i in range(4)]
        self.addCleanup(lambda: [t.cancel() for t in busy])
        await asyncio.sleep(0.05)
        rows = [await split_first_byte(mgr, wire, f"tg:t:new{i}", 0, f"s-new{i}")
                for i in range(3)]
        for t in busy:
            t.cancel()
        await asyncio.gather(*busy, return_exceptions=True)
        for row in rows:
            self.assertLess(row["queue"], 0.05, row)      # no worker starvation on a demand block
            self.assertEqual(row["retry"], 0.0, row)
            self.assertLess(row["ttfb"], 2 * (BLOCK / RATE) + 0.05, row)

    async def test_first_block_failure_costs_the_backoff_and_a_whole_block(self):
        """The one reproducible first-byte delay on the shipped default.

        A dropped attempt at the block a viewer is waiting on adds the retry-policy backoff
        (0.5 s, then 1.0 s, no jitter) and re-requests the block from its own offset, so the
        bytes the dying attempt had already pulled are wasted on top of it.  Pinned so that a
        change to the ramp, to the resume offset or to the budget has to be a decision: this
        is the delay an observer would call a slow start.
        """
        for faults, min_retry in ((1, 0.45), (2, 1.45)):
            with self.subTest(faults=faults):
                mgr = production_manager()
                self.addCleanup(mgr.close)
                wire = FakeWire(faults_per_request=faults)
                row = await split_first_byte(mgr, wire, f"tg:t:fail{faults}", 0, f"s-f{faults}")
                self.assertEqual(row["attempts"], faults + 1, row)
                self.assertGreaterEqual(row["retry"], min_retry, row)
                self.assertLess(row["retry"], min_retry + 0.35, row)
                self.assertEqual(row["bytes_pre"], BLOCK + faults * PARTIAL, row)
                self.assertEqual(row["bytes_dropped"], faults * PARTIAL, row)
                self.assertEqual(row["bytes_refetch"], faults * BLOCK, row)
                self.assertAlmostEqual(
                    sum(row[k] for k in ("setup", "queue", "retry", "read", "deliver")),
                    row["ttfb"], delta=0.05, msg=str(row))


    async def test_stalled_first_attempt_costs_the_timeout_not_the_bytes(self):
        """The hang shape: first byte = download_timeout + backoff + one block read.

        Measured slope is ~1,0 s of wait per 1,0 s of ``download_timeout_seconds``, and the
        stalled attempt moves no bytes at all, so a short timeout turns one stall into a
        ~1 s start while costing only the re-read - the arithmetic behind a soak tail that
        the reset shape alone would not explain.
        """
        for timeout, hang in ((0.3, 0.9), (0.6, 1.2)):
            with self.subTest(timeout=timeout):
                mgr = production_manager(download_timeout_seconds=timeout)
                self.addCleanup(mgr.close)
                wire = FakeWire(hang_per_request=1, hang_seconds=hang)
                row = await split_first_byte(mgr, wire, f"tg:t:hang{timeout}", 0,
                                             f"s-h{timeout}")
                self.assertEqual(row["attempts"], 2, row)
                self.assertEqual(row["bytes_dropped"], 0, row)
                self.assertEqual(row["bytes_pre"], BLOCK, row)
                self.assertLess(row["read"], timeout, row)
                self.assertAlmostEqual(row["ttfb"], timeout + 0.5 + BLOCK / RATE,
                                       delta=0.15, msg=str(row))
                self.assertAlmostEqual(
                    sum(row[k] for k in ("setup", "queue", "retry", "read", "deliver")),
                    row["ttfb"], delta=0.05, msg=str(row))


class FakeClient:
    """Modelled MTProto client: charged metadata round trips, rate-limited block reads."""

    def __init__(self, route) -> None:
        self.route = route

    async def get_entity(self, ref):
        self.route.entity_calls += 1
        a = time.monotonic()
        await asyncio.sleep(RTT_ENTITY)
        self.route.span("entity", a, time.monotonic())
        return types.SimpleNamespace(id=ref, title="test channel")

    async def get_messages(self, entity, ids=None, limit=None):
        self.route.message_calls += 1
        a = time.monotonic()
        await asyncio.sleep(RTT_MESSAGE)
        self.route.span("message", a, time.monotonic())
        doc = types.SimpleNamespace(id=7000 + int(ids or 0), size=TOTAL,
                                    duration=TOTAL / 250_000)
        return types.SimpleNamespace(id=ids, date=None, text="",
                                     media=types.SimpleNamespace(document=doc,
                                                                 alt_documents=[]))

    def iter_download(self, media, offset=0, limit=None, request_size=None):
        size = request_size or BLOCK
        pieces = max(1, int(limit or 1))

        async def gen():
            # One block is one range request: charge its whole transfer time to it.
            await asyncio.sleep((size * pieces) / RATE)
            for i in range(pieces):
                yield _payload(offset + i * size, size)
        return gen()


class PlayRoute:
    """The real resolver play route, with only the MTProto client doubled.

    ``proxy_telegram_response``, ``TelegramProvider.download_range``, the entity/message/
    size caches, ``ParallelTelegramStreamManager`` and the block downloader all run for real,
    so the phases this reports are the phases a viewer waits through.
    """

    def __init__(self, db_size: int | None = None) -> None:
        import resolver.providers.telegram as tg
        from resolver.providers.telegram import TelegramProvider
        from resolver.providers.telegram_download import _get_stream_manager_config
        from resolver.providers import telegram_filesize as tfs

        self.tg, self.TELEGRAMProvider, self.tfs = tg, TelegramProvider, tfs
        self.db_size = db_size
        self.spans: list[tuple[str, float, float]] = []
        self.attempts: list[dict] = []
        self.entity_calls = 0
        self.message_calls = 0
        self.in_size_probe = False
        self.manager = RecordingManager(**_get_stream_manager_config())
        self.saved = {
            "lease": tg._CLIENT_LEASE_SEAM,
            "auth": tg.is_channel_authorized,
            "metered": tg._make_metered_fetch,
            "global_manager": tg._get_global_stream_manager,
            "file_size": TelegramProvider.file_size,
            "account": TelegramProvider._resolve_download_account,
            "db_size": tfs.get_db_file_size,
        }
        route = self
        orig_metered = tg._make_metered_fetch
        orig_file_size = TelegramProvider.file_size
        orig_account = TelegramProvider._resolve_download_account
        orig_db = tfs.get_db_file_size

        @contextlib.asynccontextmanager
        async def lease(channel_ref=None, affinity_account=None, **kw):
            a = time.monotonic()
            await asyncio.sleep(0)                  # router bookkeeping, not the network
            route.span("lease", a, time.monotonic())
            yield ("acct-test", FakeClient(route))

        def metered(client, target):
            inner = orig_metered(client, target)

            async def fetch(off, ln):
                rec = {"blk": off // BLOCK, "len": ln, "bytes": 0, "failed": False,
                       "t_start": time.monotonic()}
                route.attempts.append(rec)
                try:
                    data = await inner(off, ln)
                except BaseException:
                    rec["failed"] = True
                    rec["t_end"] = time.monotonic()
                    raise
                rec["bytes"] = len(data)
                rec["t_end"] = time.monotonic()
                return data
            return fetch

        async def file_size(self_p, ref):
            a = time.monotonic()
            route.in_size_probe = True
            try:
                return await orig_file_size(self_p, ref)
            finally:
                route.in_size_probe = False
                route.span("size_total", a, time.monotonic())

        async def account(self_p, affinity_account, channel_ref):
            a = time.monotonic()
            r = await orig_account(self_p, affinity_account, channel_ref)
            route.span("account", a, time.monotonic())
            return r

        def db_size(ref, db_url=None):
            # The videos row is the production answer for a known clip; None is a miss,
            # which is what makes the size probe fall through to MTProto metadata.
            return route.db_size if route.db_size else orig_db(ref, None)

        tg._CLIENT_LEASE_SEAM = lease
        tg.is_channel_authorized = lambda channel_ref: True
        tg._make_metered_fetch = metered
        tg._get_global_stream_manager = lambda: route.manager
        TelegramProvider.file_size = file_size
        TelegramProvider._resolve_download_account = account
        tfs.get_db_file_size = db_size

    def span(self, label, a, b):
        # A metadata round trip is booked to the stage that had to make it, so the same
        # fetch can never be counted in two places.
        if label in ("entity", "message"):
            label = "metadata_size" if self.in_size_probe else "metadata_stream"
        self.spans.append((label, a, b))

    async def close(self):
        await self.manager.close()
        for name, value in self.saved.items():
            if name == "lease":
                self.tg._CLIENT_LEASE_SEAM = value
            elif name == "auth":
                self.tg.is_channel_authorized = value
            elif name == "metered":
                self.tg._make_metered_fetch = value
            elif name == "global_manager":
                self.tg._get_global_stream_manager = value
            elif name == "db_size":
                self.tfs.get_db_file_size = value
            else:
                setattr(self.TELEGRAMProvider, name, value)

    @staticmethod
    def _parse_range(rng_raw, total):
        if not rng_raw or not str(rng_raw).startswith("bytes="):
            return None
        start, _, end = str(rng_raw)[len("bytes="):].partition("-")
        lo = int(start or 0)
        return (lo, None) if not end else (lo, int(end) - lo + 1)

    async def play(self, ref: str, range_header: str | None = None) -> dict:
        import resolver.telegram_proxy as tproxy

        class Req:
            method = "GET"
            headers = {}
            receive = None

        req = Req()
        if range_header:
            req.headers["range"] = range_header
        self.spans = []
        self.attempts = []
        self.entity_calls = 0
        self.message_calls = 0
        services = tproxy.TelegramProxyServices(
            get_provider=lambda name: self.provider,
            parse_range_request=self._parse_range,
            asyncio=asyncio, inspect=inspect, record_file_size=None,
            transfer_role="playback",
        )
        want_blk = (int(str(range_header or "bytes=0").split("=")[1].split("-")[0] or 0)
                    // BLOCK) if range_header else 0
        t0 = time.monotonic()
        resp = await tproxy.proxy_telegram_response(req, f"tg://{ref}", None, services=services)
        it = resp.body_iterator.__aiter__()
        first = await it.__anext__()
        t_first = time.monotonic()
        with contextlib.suppress(Exception):
            await resp.body_iterator.aclose()

        totals: dict[str, float] = {}
        for label, a, b in self.spans:
            totals[label] = totals.get(label, 0.0) + (b - a)
        mine = [a for a in self.attempts if a["blk"] == want_blk and "t_end" in a]
        landed = [a for a in mine if not a["failed"]]
        delivering = landed[0] if landed else None
        cached = delivering is None
        retry = 0.0
        for prev, nxt in zip(mine, mine[1:]):
            retry += prev["t_end"] - prev["t_start"]
            retry += max(0.0, nxt["t_start"] - prev["t_end"])
        t_job = min((t for t in self.manager.demand_attached.values() if t >= t0),
                    default=t_first)
        queue = (t_first - t_job) if cached else (mine[0]["t_start"] - t_job)
        return {
            "ttfb": t_first - t0,
            "cached": cached,
            "size_probe": totals.get("size_total", 0.0),
            "metadata_size": totals.get("metadata_size", 0.0),
            "metadata_stream": totals.get("metadata_stream", 0.0),
            "account": totals.get("account", 0.0),
            "lease": totals.get("lease", 0.0),
            "queue": max(0.0, queue),
            "retry": retry,
            "read": 0.0 if cached else delivering["t_end"] - delivering["t_start"],
            "deliver": 0.0 if cached else t_first - delivering["t_end"],
            "entity_calls": self.entity_calls,
            "message_calls": self.message_calls,
            # Wire movement for the block this reader waited on, kept apart from the
            # manager's own read-ahead, which can land a second block during metadata.
            "bytes_block": sum(a["bytes"] for a in mine),
            "bytes_pre": sum(a["bytes"] for a in self.attempts),
            "bytes_first": len(first),
        }


class RoutePhaseTest(unittest.IsolatedAsyncioTestCase):
    """Source acquisition in front of the first byte, which the soak could not see."""

    async def _route(self, db_size=None):
        from resolver.providers import telegram_message_cache as mc
        from resolver.providers import telegram_filesize as tfs

        route = PlayRoute(db_size=db_size)
        route.provider = route.TELEGRAMProvider()
        mc._MESSAGE_CACHE.clear()
        mc._ENTITY_CACHE.clear()
        tfs.clear_file_size_cache()
        self.addCleanup(route.close)
        self.addCleanup(mc._MESSAGE_CACHE.clear)
        self.addCleanup(mc._ENTITY_CACHE.clear)
        self.addCleanup(tfs.clear_file_size_cache)
        return route

    async def test_cold_play_pays_source_metadata_before_the_read(self):
        route = await self._route()
        row = await route.play("-1002000:4300:11300")
        self.assertEqual(row["entity_calls"], 1, row)
        self.assertEqual(row["message_calls"], 1, row)
        self.assertGreater(row["metadata_size"], RTT_ENTITY + RTT_MESSAGE - 0.02, row)
        # The metadata is serial: it is finished before the block is even requested.
        self.assertGreater(row["ttfb"], row["read"] + RTT_ENTITY + RTT_MESSAGE - 0.05, row)
        self.assertLess(row["queue"], 0.02, row)
        self.assertEqual(row["retry"], 0.0, row)
        self.assertEqual(row["bytes_block"], route.manager.block_size, row)

    async def test_repeat_play_of_one_clip_transfers_nothing(self):
        route = await self._route()
        cold = await route.play("-1002001:4310:11310")
        warm = await route.play("-1002001:4310:11310")
        self.assertFalse(cold["cached"])
        self.assertTrue(warm["cached"], warm)
        self.assertEqual(warm["bytes_pre"], 0, warm)
        self.assertEqual(warm["bytes_block"], 0, warm)
        self.assertEqual(warm["message_calls"], 0, warm)
        self.assertLess(warm["ttfb"], 0.02, warm)

    async def test_size_probe_and_download_share_one_metadata_fetch(self):
        """A cold clip costs one metadata round trip set, not two.

        ``file_size`` resolves the message and the stream stage then reads it from cache;
        if that sharing ever breaks, a play pays the round trip twice and this fails.
        """
        route = await self._route()
        row = await route.play("-1002002:4320:11320")
        self.assertEqual(row["entity_calls"], 1, row)
        self.assertEqual(row["message_calls"], 1, row)
        self.assertEqual(row["metadata_stream"], 0.0, row)
        self.assertGreater(row["metadata_size"], 0.0, row)

    async def test_known_size_moves_the_metadata_trip_into_the_stream_stage(self):
        """With the size in the videos table, the message fetch happens behind the read."""
        route = await self._route(db_size=TOTAL)
        row = await route.play("-1002003:4330:11330")
        self.assertLess(row["size_probe"], 0.02, row)
        self.assertEqual(row["metadata_size"], 0.0, row)
        self.assertGreater(row["metadata_stream"], RTT_MESSAGE - 0.02, row)
        self.assertEqual(row["message_calls"], 1, row)
        self.assertEqual(row["bytes_block"], route.manager.block_size, row)

    async def test_film_change_in_a_known_channel_skips_the_entity_trip(self):
        route = await self._route(db_size=TOTAL)
        first = await route.play("-1002004:4340:11340")      # opens the channel
        again = await route.play("-1002004:4341:11341")      # the film change
        self.assertEqual(again["entity_calls"], 0, again)
        self.assertEqual(again["message_calls"], 1, again)
        self.assertLess(again["metadata_stream"], first["metadata_stream"] + 0.01, again)
        self.assertLess(again["queue"], 0.02, again)
        self.assertEqual(again["retry"], 0.0, again)
        self.assertLess(again["ttfb"], first["ttfb"], f"first={first} switch={again}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
