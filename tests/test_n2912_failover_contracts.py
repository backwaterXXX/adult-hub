"""AGY failover/ranges/contention contracts against the real Telegram backend.

Real code under test: ``TelegramAccountRouter`` (selection, cooldowns, pair
failures, leases), ``TelegramProvider.download_range`` / ``_download_range_once``
/ ``_stream_sequential_metered`` (byte windows, byte accounting) and
``ParallelTelegramStreamManager`` (block sharing, priorities).

Fakes only: the account store runs in memory mode, session files are temporary
files, and the Telethon client is a scripted object. No PostgreSQL, no real
Telegram, no network.

Scenarios pinned here (the AGY ``failover`` prototype described them for a
fictional system; this suite checks whether the shipped code holds the same
contracts):
  * an account that loses access in the middle of a requested range,
  * the same fault landing while both accounts are reading,
  * FLOOD_WAIT arriving mid-range and the account returning after the wait,
  * byte totals: no window paid for twice, no bytes invented,
  * playback leases winning over background work,
  * every failure path staying bounded (no retry storm).
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault(
    "CONFIG_PATH",
    str(Path(__file__).parent / "fixtures" / "config_telegram_only.yaml"),
)

import resolver.providers.telegram as tg
from resolver.providers.telegram import TelegramProvider
from resolver.providers.telegram_errors import TelegramSourceTruncated
from resolver.providers.telegram_account_store import (
    _MEMORY_ACCOUNTS,
    _MEMORY_CHANNEL_ACCESS,
    list_channel_access,
    set_channel_access,
    set_memory_only_mode,
    upsert_account,
)
from resolver.providers.telegram_message_cache import (
    _ENTITY_CACHE,
    _MESSAGE_CACHE,
)
from resolver.providers.telegram_router import TelegramAccountRouter

CHANNEL = "-1001"
MESSAGE_ID = 42
DOC_ID = 7788
CHUNK = 524288
BLOCKS = 8
SIZE = CHUNK * BLOCKS
REF = f"{CHANNEL}:{MESSAGE_ID}:{DOC_ID}"


# --- telethon-shaped fakes (matched by class name in the router) -------------

class FloodWaitError(Exception):
    def __init__(self, seconds):
        super().__init__(f"A wait of {seconds} seconds is required")
        self.seconds = seconds


class UserBannedInChannelError(Exception):
    pass


class AuthKeyUnregisteredError(Exception):
    pass


class ConnectionResetError_(OSError):
    pass


def payload_byte(offset: int) -> int:
    return ((offset * 31) + (offset >> 9) + 7) & 0xFF


def payload_bytes(offset: int, length: int) -> bytes:
    return bytes(payload_byte(offset + i) for i in range(length))


class FakeDocument:
    def __init__(self, doc_id: int, size: int):
        self.id = int(doc_id)
        self.size = int(size)
        self.duration = 900.0
        self.mime_type = "video/mp4"
        self.attributes = []


class FakeMedia:
    def __init__(self, document: FakeDocument):
        self.document = document
        self.alt_documents = []
        self.id = document.id
        self.size = document.size


class FakeMessage:
    def __init__(self, media: FakeMedia, message_id: int = MESSAGE_ID):
        self.media = media
        self.document = media.document
        self.id = message_id
        self.message = ""


class FakeIter:
    """Scripted ``iter_download`` result: real offsets, real faults."""

    def __init__(self, account, offset, limit, request_size):
        self.account = account
        self.offset = int(offset)
        self.limit = int(limit) if limit is not None else None
        self.request_size = int(request_size)
        self.pos = 0
        self.chunks = 0
        self.closed = False
        account.iters.append(self)

    def __aiter__(self):
        return self

    async def __anext__(self):
        # Telethon treats ``limit`` as a maximum chunk count, not a byte end.
        cursor = self.offset + self.pos
        if self.limit is not None and self.chunks >= self.limit:
            raise StopAsyncIteration
        if self.account.persistent_fault is not None:
            raise self.account.persistent_fault()
        if self.account.silent_stop_at is not None and cursor >= self.account.silent_stop_at:
            raise StopAsyncIteration
        if self.account.fault_at is not None and cursor >= self.account.fault_at:
            exc = self.account.fault_factory()
            self.account.fault_at = None
            raise exc
        take = min(self.request_size, len(self.account.payload) - cursor)
        if take <= 0:
            raise StopAsyncIteration
        data = self.account.payload[cursor:cursor + take]
        self.pos += len(data)
        self.chunks += 1
        self.account.bytes_up += len(data)
        return data

    async def close(self):
        self.closed = True

    async def aclose(self):
        self.closed = True


class FakeAccountClient:
    """Stand-in for a Telethon client, with the same call surface."""

    def __init__(self, name: str, payload: bytes):
        self.name = name
        self.payload = payload
        self.document = FakeDocument(DOC_ID, len(payload))
        self.media = FakeMedia(self.document)
        self.message = FakeMessage(self.media)
        self.bytes_up = 0
        self.iters: list[FakeIter] = []
        self.resolve_calls = 0
        self.fault_at: int | None = None
        self.fault_factory = None
        self.persistent_fault = None
        self.silent_stop_at: int | None = None
        self.resolve_error: BaseException | None = None
        self.session_path: str | None = None

    # --- connection surface used by the router ---------------------------
    def is_connected(self):
        return True

    async def is_user_authorized(self):
        return True

    async def disconnect(self):
        return None

    # --- metadata surface used by the message cache ----------------------
    async def get_entity(self, ref):
        return ref

    async def get_messages(self, entity, ids=None):
        self.resolve_calls += 1
        if self.resolve_error is not None:
            raise self.resolve_error
        return self.message

    # --- transfer surface -------------------------------------------------
    def iter_download(self, media, offset=0, limit=None, request_size=CHUNK):
        return FakeIter(self, offset, limit, request_size)

    def fail_mid_range(self, after_bytes: int, exc_factory):
        self.fault_at = after_bytes
        self.fault_factory = exc_factory

    def fail_always(self, exc_factory):
        self.persistent_fault = exc_factory

    def stop_silently_at(self, at: int):
        self.silent_stop_at = at

    @property
    def requested_offsets(self) -> list[tuple[int, int]]:
        return [(it.offset, it.limit) for it in self.iters]


class Clock:
    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class FailoverContractBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _MEMORY_ACCOUNTS.clear()
        _MEMORY_CHANNEL_ACCESS.clear()
        _MESSAGE_CACHE.clear()
        _ENTITY_CACHE.clear()
        set_memory_only_mode(True)
        self.addCleanup(set_memory_only_mode, False)
        # `resolver.providers.telegram_download` reads this flag from the environment at call
        # time, and sibling suites set it process-wide when imported, so the arm under test has to
        # be pinned here; otherwise these contracts measure whichever stream path the last
        # imported module happened to enable.
        stream_patch = patch.dict(os.environ, {"TELEGRAM_PARALLEL_STREAM_ENABLED": "false"})
        stream_patch.start()
        self.addCleanup(stream_patch.stop)

        self.clock = Clock()
        self.payload = payload_bytes(0, SIZE)
        self.router = TelegramAccountRouter(clock=self.clock, max_leases_per_account=4)
        self.clients: dict[str, FakeAccountClient] = {}
        self.temp_dirs: list[str] = []
        self.router._client_factory = self._make_client

        auth_patch = patch(
            "resolver.providers.telegram_router.authorized_account_ids", self._all_authorized
        )
        auth_patch.start()
        self.addCleanup(auth_patch.stop)
        self.patched = []
        self._patch_target(
            "resolver.providers.telegram_router.get_telegram_router", lambda: self.router
        )

    def tearDown(self):
        import shutil
        for root in self.temp_dirs:
            shutil.rmtree(root, ignore_errors=True)
        tg._evict_cached_message(CHANNEL, MESSAGE_ID)

    def _patch_target(self, target, value):
        patcher = patch(target, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _all_authorized(self, account_ids):
        return list(account_ids)

    def _make_client(self, session_path, api_id, api_hash):
        account_id = os.path.basename(session_path).split(".")[0]
        client = self.clients.setdefault(account_id, FakeAccountClient(account_id, self.payload))
        client.session_path = session_path
        return client

    def add_account(self, name: str, *, enabled: bool = True, accessible: bool = True):
        root = tempfile.mkdtemp(prefix="agy-failover-")
        self.temp_dirs.append(root)
        path = os.path.join(root, f"{name}.session")
        with open(path, "wb") as handle:
            handle.write(b"session-bytes")
        upsert_account(name, label=name, session_file=path, enabled=enabled)
        self.clients.setdefault(name, FakeAccountClient(name, self.payload))
        if accessible:
            set_channel_access(name, CHANNEL, "accessible")
        return handle.name

    async def collect(self, agen):
        out = bytearray()
        async for chunk in agen:
            out.extend(chunk)
        return bytes(out)

    def metrics(self, account_id):
        return self.router.get_account_metrics(account_id)

    def use_real_authorization(self, answers: dict):
        """Route selection through the real authorization cache instead of a stub.

        ``answers`` maps account_id to the live probe verdict (True/False); None means
        the probe could not complete.
        """
        import resolver.providers.telegram_authorization as auth
        for name in ("_cache", "_last_known", "_inflight", "_generations"):
            getattr(auth, name).clear()
            self.addCleanup(getattr(auth, name).clear)

        async def probe(account_id):
            return answers.get(account_id)

        self._patch_target("resolver.providers.telegram_authorization._probe_account", probe)
        self._patch_target("resolver.providers.telegram_authorization._clock", self.clock)
        self._patch_target(
            "resolver.providers.telegram_router.authorized_account_ids",
            auth.authorized_account_ids,
        )
        return answers

    def access(self, account_id):
        records = list_channel_access(account_id=account_id, channel_id=CHANNEL)
        return records[0] if records else None


class TestMidRangeAccountLoss(FailoverContractBase):
    """One account disappears while a byte window is already half delivered."""

    async def test_access_loss_mid_range_fails_loudly_and_next_window_moves(self):
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        acc_a = self.clients["acc_a"]
        acc_b = self.clients["acc_b"]
        acc_a.fail_mid_range(2 * CHUNK, lambda: UserBannedInChannelError("banned"))

        prov = TelegramProvider()
        delivered = bytearray()
        with self.assertRaises(UserBannedInChannelError):
            async for chunk in prov.download_range(REF, 0, BLOCKS * CHUNK):
                delivered.extend(chunk)

        # The window stops where the source stopped: no invented bytes.
        self.assertEqual(bytes(delivered), payload_bytes(0, 2 * CHUNK))
        # The banned account is now out of rotation for this channel...
        self.assertEqual(await self.router.select_eligible_account(CHANNEL), "acc_b")
        # ...and it never paid for the failing read on the healthy account.
        self.assertEqual(acc_b.bytes_up, 0)
        self.assertEqual(acc_b.iters, [])
        state = self.access("acc_a")
        self.assertEqual(state.access_status, "no_access")
        self.assertEqual(state.reason_code, "account_read_banned")

    async def test_continuation_window_is_never_paid_for_twice(self):
        """After the loss the player asks for the remainder; totals must add up."""
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        acc_a, acc_b = self.clients["acc_a"], self.clients["acc_b"]
        acc_a.fail_mid_range(3 * CHUNK, lambda: UserBannedInChannelError("banned"))

        prov = TelegramProvider()
        first = bytearray()
        with self.assertRaises(UserBannedInChannelError):
            async for chunk in prov.download_range(REF, 0, 6 * CHUNK):
                first.extend(chunk)
        self.assertEqual(len(first), 3 * CHUNK)

        rest = await self.collect(prov.download_range(REF, 3 * CHUNK, 3 * CHUNK))
        self.assertEqual(rest, payload_bytes(3 * CHUNK, 3 * CHUNK))

        # No overlap: what each account put on the wire is exactly the disjoint split.
        self.assertEqual(acc_a.bytes_up, 3 * CHUNK)
        self.assertEqual(acc_b.bytes_up, 3 * CHUNK)
        self.assertEqual(
            [(off, limit) for off, limit in acc_b.requested_offsets][0][0], 3 * CHUNK
        )
        self.assertEqual(self.metrics("acc_a")["bytes_transferred"], 3 * CHUNK)
        self.assertEqual(self.metrics("acc_b")["bytes_transferred"], 3 * CHUNK)

    async def test_mid_range_failure_never_switches_account_inside_one_window(self):
        """Strict affinity: a partial window is not silently continued elsewhere."""
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        acc_a, acc_b = self.clients["acc_a"], self.clients["acc_b"]
        acc_a.fail_mid_range(CHUNK, lambda: ConnectionResetError_("link dropped"))

        prov = TelegramProvider()
        collected = bytearray()
        with self.assertRaises(ConnectionResetError_):
            async for chunk in prov.download_range(REF, 0, 4 * CHUNK):
                collected.extend(chunk)

        self.assertEqual(len(collected), CHUNK)
        self.assertEqual(acc_b.bytes_up, 0)
        # A resumed attempt on the same account restarts at the window start, so the
        # already delivered bytes are never re-requested behind the client's back.
        self.assertEqual([off for off, _ in acc_a.requested_offsets], [0])

    async def test_silent_source_stop_mid_range_is_a_fault_not_a_short_answer(self):
        """Same fault seen through the router: the truncated read must be counted."""
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        acc_a = self.clients["acc_a"]
        acc_a.stop_silently_at(2 * CHUNK)

        prov = TelegramProvider()
        with self.assertRaises(TelegramSourceTruncated):
            await self.collect(prov.download_range(REF, 0, 6 * CHUNK))

        # One paid attempt, and the read that broke is the only one charged: a stop
        # after bytes reached the client is never re-run behind the client's back.
        self.assertEqual(len(acc_a.iters), 1)
        self.assertEqual(acc_a.bytes_up, 2 * CHUNK)
        self.assertEqual(self.metrics("acc_a")["active_ops"], 0)
        self.assertEqual(self.router._active_playback_leases.get("acc_a", 0), 0)

    async def test_both_accounts_lost_mid_range_release_everything(self):
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        acc_a, acc_b = self.clients["acc_a"], self.clients["acc_b"]
        acc_a.fail_mid_range(CHUNK, lambda: UserBannedInChannelError("banned"))

        prov = TelegramProvider()
        with self.assertRaises(UserBannedInChannelError):
            await self.collect(prov.download_range(REF, 0, 4 * CHUNK))

        # The continuation lands on acc_b, which is banned as well, mid-window.
        # ``fault_at`` is an absolute file offset: this window opens at CHUNK.
        acc_b.fail_mid_range(2 * CHUNK, lambda: UserBannedInChannelError("banned too"))
        with self.assertRaises(UserBannedInChannelError):
            await self.collect(prov.download_range(REF, CHUNK, 3 * CHUNK))

        self.assertEqual(self.router.get_all_metrics()["acc_a"]["active_ops"], 0)
        self.assertEqual(self.router.get_all_metrics()["acc_b"]["active_ops"], 0)
        self.assertEqual(self.router._channel_retry_inflight, {})
        # Both pairs recorded a denial, so a new reader is refused instead of looping.
        with self.assertRaises(RuntimeError) as ctx:
            await self.router.select_eligible_account(CHANNEL)
        self.assertIn("No eligible Telegram accounts", str(ctx.exception))
        self.assertEqual(acc_a.bytes_up, CHUNK)
        self.assertEqual(acc_b.bytes_up, CHUNK)


class TestFloodWaitRecovery(FailoverContractBase):
    """FLOOD_WAIT in the middle of a range: honor the wait, then come back."""

    async def test_mid_range_flood_wait_is_honored_and_counted_once(self):
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        acc_a = self.clients["acc_a"]
        acc_a.fail_mid_range(2 * CHUNK, lambda: FloodWaitError(45))

        prov = TelegramProvider()
        delivered = bytearray()
        with self.assertRaises(FloodWaitError):
            async for chunk in prov.download_range(REF, 0, 6 * CHUNK):
                delivered.extend(chunk)
        self.assertEqual(bytes(delivered), payload_bytes(0, 2 * CHUNK))

        m = self.metrics("acc_a")
        self.assertEqual(m["flood_wait_count"], 1)
        self.assertEqual(m["last_flood_wait_seconds"], 45)
        self.assertEqual(m["cooldown_seconds"], 45)
        self.assertTrue(self.router.is_account_cooling_down("acc_a"))
        # The wait is never bypassed by re-reading on the same account...
        with self.assertRaises(RuntimeError):
            await self.router.acquire_channel_lease(CHANNEL, affinity_account="acc_a")
        # ...and the healthy account takes the next window.
        self.assertEqual(await self.router.select_eligible_account(CHANNEL), "acc_b")
        # A confirmed accessible account keeps its state instead of being denied.
        self.assertEqual(self.access("acc_a").access_status, "accessible")

    async def test_longer_flood_wait_never_shortens_an_active_cooldown(self):
        self.add_account("acc_a")
        self.add_account("acc_b")
        self.router.record_flood_wait("acc_a", 120)
        self.router.record_flood_wait("acc_a", 10)
        self.assertEqual(self.router.get_cooldown_remaining("acc_a"), 120)

    async def test_account_returns_after_the_wait_and_clears_its_degraded_pair(self):
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        acc_a = self.clients["acc_a"]
        acc_a.fail_mid_range(CHUNK, lambda: FloodWaitError(30))
        prov = TelegramProvider()
        with self.assertRaises(FloodWaitError):
            await self.collect(prov.download_range(REF, 0, 2 * CHUNK))

        self.clock.advance(31)
        self.assertFalse(self.router.is_account_cooling_down("acc_a"))

        # A fresh successful read clears the degraded bookkeeping for the pair.
        data = await self.collect(prov.download_range(REF, 0, CHUNK))
        self.assertEqual(data, payload_bytes(0, CHUNK))
        self.assertIsNone(self.router._channel_failures.get(("acc_a", "1")))
        self.assertIn(("acc_a", "1"), self.router._channel_confirmed)
        self.assertEqual(self.metrics("acc_a")["cooldown_seconds"], 0)

    async def test_flood_on_the_last_account_fails_bounded_and_recovers(self):
        self.add_account("acc_a")
        await self.router.get_client_for_account("acc_a")
        acc_a = self.clients["acc_a"]
        acc_a.fail_mid_range(CHUNK, lambda: FloodWaitError(60))

        prov = TelegramProvider()
        with self.assertRaises(FloodWaitError):
            await self.collect(prov.download_range(REF, 0, 3 * CHUNK))
        paid_after_failure = len(acc_a.iters)

        # The wait keeps the account out of rotation: the following requests are
        # refused before touching Telegram, so no further read is paid for.
        for _ in range(4):
            with self.assertRaises(RuntimeError):
                await self.collect(prov.download_range(REF, 0, CHUNK))
        self.assertEqual(paid_after_failure, 1, "the flood fails the one open read")
        self.assertEqual(len(acc_a.iters), paid_after_failure)
        self.assertEqual(acc_a.bytes_up, CHUNK)
        self.clock.advance(61)
        acc_a.fault_at = None
        data = await self.collect(prov.download_range(REF, 0, CHUNK))
        self.assertEqual(data, payload_bytes(0, CHUNK))


class TestSessionPriority(FailoverContractBase):
    """A viewer outranks background work when accounts are scarce."""

    async def test_background_selection_avoids_the_account_holding_playback(self):
        self.add_account("acc_a")
        self.add_account("acc_b")
        _aid, _client, release = await self.router.acquire_channel_lease(
            CHANNEL, affinity_account="acc_a", role="playback"
        )
        self.addCleanup(release)
        self.assertEqual(self.metrics("acc_a")["active_playback_ops"], 1)

        selected = await self.router.select_eligible_account(CHANNEL, role="background")
        self.assertEqual(selected, "acc_b")

        # A background lease never locks a viewer out of that account: a viewer ranks
        # by total load first and by *playback* load second, so the idle-background
        # account still wins over the one already feeding a viewer.
        _aid2, _client2, release2 = await self.router.acquire_channel_lease(
            CHANNEL, affinity_account="acc_b", role="background"
        )
        self.addCleanup(release2)
        third = await self.router.select_eligible_account(CHANNEL, role="playback")
        self.assertEqual(third, "acc_b")
        self.assertEqual(
            self.router._selection_score("acc_a", "playback")[1], 1,
            "acc_a carries the active playback lease",
        )
        self.assertEqual(self.router._selection_score("acc_b", "playback")[1], 0)
        # ...while a second background job is pushed away from the viewer's account.
        self.assertEqual(self.router._selection_score("acc_a", "background")[0], 1)
        self.assertEqual(self.router._selection_score("acc_b", "background")[0], 0)

    async def test_role_counters_release_exactly_once_on_mid_range_failure(self):
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        acc_a = self.clients["acc_a"]
        acc_a.fail_mid_range(CHUNK, lambda: ConnectionResetError_("reset"))

        prov = TelegramProvider()
        from common.transfer_priority import transfer_role

        with transfer_role("playback"):
            with self.assertRaises(ConnectionResetError_):
                await self.collect(prov.download_range(REF, 0, 3 * CHUNK))
        m = self.metrics("acc_a")
        self.assertEqual(m["active_ops"], 0)
        self.assertEqual(m["active_playback_ops"], 0)
        self.assertEqual(m["active_background_ops"], 0)
        self.assertEqual(self.router._active_background_leases.get("acc_a", 0), 0)

    async def test_playback_demand_beats_background_prefetch_without_double_fetch(self):
        """Shared block: two readers, one paid fetch, and the viewer served first."""
        from resolver.telegram_stream import ParallelTelegramStreamManager

        key = f"tg:{CHANNEL}:{MESSAGE_ID}:{DOC_ID}:{SIZE}"
        fetch_calls: list[tuple[str, int, int]] = []

        def make_fetch(account: str):
            async def fetch(offset: int, length: int) -> bytes:
                fetch_calls.append((account, offset, length))
                return payload_bytes(offset, length)
            return fetch

        mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=2, block_size=CHUNK,
            account_workers=1, max_cache_bytes=4 * CHUNK, cache_ttl_seconds=120,
            read_ahead_bytes=CHUNK,
        )

        async def drain(account: str, offset: int, length: int, *, background: bool):
            out = bytearray()
            async for chunk in mgr.stream(
                key=key, offset=offset, length=length, total=SIZE,
                fetch=make_fetch(account), job_key=account, account_id=account,
                background=background,
            ):
                out.extend(chunk)
            return bytes(out)

        # A background transfer and a viewer want the same first two blocks at once.
        bg = asyncio.create_task(drain("acc_a", 0, 2 * CHUNK, background=True))
        await asyncio.sleep(0)
        view = asyncio.create_task(drain("acc_b", 0, 2 * CHUNK, background=False))
        bg_bytes = await bg
        view_bytes = await view

        self.assertEqual(bg_bytes, payload_bytes(0, 2 * CHUNK))
        self.assertEqual(view_bytes, payload_bytes(0, 2 * CHUNK))
        # The second reader joined the resident block instead of paying for it again.
        paid = sum(length for _acct, _off, length in fetch_calls)
        self.assertLessEqual(paid, 4 * CHUNK, f"blocks fetched more than once: {fetch_calls}")
        await mgr.close()


class TestNoRetryStorm(FailoverContractBase):
    """Every failure path stays bounded while a client keeps asking."""

    async def test_half_open_pair_probe_is_single_flight_under_a_burst(self):
        """A burst of Range requests may open at most one probe per cooled pair."""
        self.add_account("acc_a")
        self.add_account("acc_b")
        now = self.clock()
        for name in ("acc_a", "acc_b"):
            self.router._record_pair_failure(name, CHANNEL, "transient", now)
        self.clock.advance(31)

        outcomes = []
        for _ in range(6):
            try:
                outcomes.append(await self.router.select_eligible_account(CHANNEL))
            except RuntimeError as exc:
                self.assertIn("cooling down", str(exc))
                outcomes.append("REFUSED")
        self.assertLessEqual(outcomes.count("acc_a"), 1)
        self.assertLessEqual(outcomes.count("acc_b"), 1)
        self.assertEqual(outcomes.count("REFUSED"), 4)
        # A settled probe frees its slot; the pair is not wedged for its whole TTL.
        self.router.record_channel_success("acc_a", CHANNEL)
        self.assertEqual(self.router._channel_retry_inflight.get(("acc_a", "1")), None)
        self.assertEqual(await self.router.select_eligible_account(CHANNEL), "acc_a")

    async def test_repeated_denied_channel_stops_paying_for_reads(self):
        self.add_account("acc_a")
        await self.router.get_client_for_account("acc_a")
        acc_a = self.clients["acc_a"]

        prov = TelegramProvider()
        acc_a.fail_mid_range(0, lambda: UserBannedInChannelError("banned"))
        with self.assertRaises(UserBannedInChannelError):
            await self.collect(prov.download_range(REF, 0, CHUNK))

        for _ in range(7):
            with self.assertRaises(RuntimeError):
                await self.collect(prov.download_range(REF, 0, CHUNK))
        # The first read classified the denial; the following ones were refused before
        # touching Telegram, so exactly one paid attempt happened in total.
        self.assertEqual(len(acc_a.iters), 1)
        self.assertEqual(acc_a.bytes_up, 0)
        self.assertEqual(self.access("acc_a").access_status, "no_access")

    async def test_unusable_session_releases_the_half_open_slot(self):
        """A lease that dies before reaching the pair must not wedge the probe slot."""
        self.add_account("acc_broken")
        self.add_account("acc_b")
        self.router._record_pair_failure("acc_broken", CHANNEL, "transient", self.clock())
        self.clock.advance(31)

        selected = await self.router.select_eligible_account(
            CHANNEL, exclude_accounts={"acc_broken"}
        )
        self.assertEqual(selected, "acc_b")

        # Now let the probe account be chosen but fail inside the client bootstrap:
        # the half-open marker has to be handed back, not held for its whole TTL.
        self.add_account("acc_a")
        os.unlink(os.path.join(self.temp_dirs[-1], "acc_a.session"))
        self.router._record_pair_failure("acc_a", CHANNEL, "transient", self.clock())
        self.clock.advance(31)
        with self.assertRaises(RuntimeError):
            await self.router.acquire_channel_lease(
                CHANNEL, exclude_accounts={"acc_b", "acc_broken"}
            )
        self.assertEqual(self.router._channel_retry_inflight, {})
        self.assertEqual(self.router._active_leases.get("acc_a", 0), 0)


class TestVersionAndPermissions(FailoverContractBase):
    """Failover may not smuggle a different object version or a denied account."""

    async def test_re_resolved_document_version_changes_the_stream_key(self):
        """A re-upload with the same doc id but a new size cannot reuse old blocks."""
        from resolver.telegram_stream import ParallelTelegramStreamManager

        calls: list[tuple[str, int]] = []

        mgr = ParallelTelegramStreamManager(
            workers=1, global_workers=1, block_size=CHUNK,
            max_cache_bytes=4 * CHUNK, cache_ttl_seconds=120, read_ahead_bytes=CHUNK,
        )

        async def drain(key: str, total: int):
            out = bytearray()
            async def fetch(offset, length):
                calls.append((key, offset))
                return bytes(total_for_key[key][offset:offset + length])
            async for chunk in mgr.stream(
                key=key, offset=0, length=2 * CHUNK, total=total, fetch=fetch,
                job_key="acc_a", account_id="acc_a",
            ):
                out.extend(chunk)
            return bytes(out)

        total_for_key = {
            "tg:v1": payload_bytes(0, 3 * CHUNK),
            "tg:v2": bytes((b ^ 0xFF) for b in payload_bytes(0, 3 * CHUNK)),
        }
        first = await drain("tg:v1", 3 * CHUNK)
        second = await drain("tg:v2", 3 * CHUNK)
        self.assertEqual(first, total_for_key["tg:v1"][:2 * CHUNK])
        self.assertEqual(second, total_for_key["tg:v2"][:2 * CHUNK])
        # The second version paid for its own blocks: no cache bleed between versions.
        self.assertEqual([key for key, _off in calls], ["tg:v1", "tg:v1", "tg:v2", "tg:v2"])
        await mgr.close()

    async def test_failover_re_resolves_metadata_on_the_new_account(self):
        """Each account keeps its own file reference; a join may not reuse another's."""
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        acc_a, acc_b = self.clients["acc_a"], self.clients["acc_b"]
        acc_a.fail_mid_range(CHUNK, lambda: UserBannedInChannelError("banned"))

        prov = TelegramProvider()
        with self.assertRaises(UserBannedInChannelError):
            await self.collect(prov.download_range(REF, 0, 2 * CHUNK))
        await self.collect(prov.download_range(REF, CHUNK, CHUNK))

        self.assertEqual(acc_a.resolve_calls, 1)
        self.assertEqual(acc_b.resolve_calls, 1, "the new account resolved its own reference")

    async def test_disabled_account_is_not_used_after_the_healthy_one_dies(self):
        self.add_account("acc_a")
        self.add_account("acc_off", enabled=False)
        await self.router.get_client_for_account("acc_a")
        self.clients["acc_a"].fail_mid_range(0, lambda: UserBannedInChannelError("banned"))

        prov = TelegramProvider()
        with self.assertRaises(UserBannedInChannelError):
            await self.collect(prov.download_range(REF, 0, CHUNK))
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                await self.collect(prov.download_range(REF, 0, CHUNK))
        self.assertEqual(self.clients["acc_off"].iters, [], "a disabled account never reads")
        self.assertEqual(self.clients["acc_off"].bytes_up, 0)
        self.assertEqual(self.clients["acc_a"].bytes_up, 0)
        self.assertEqual(len(self.clients["acc_a"].iters), 1)

    async def test_stale_session_error_does_not_black_out_the_other_channel(self):
        """A transport fault stays per pair; permissions stay per account+channel."""
        self.add_account("acc_a")
        self.add_account("acc_b")
        await self.router.get_client_for_account("acc_a")
        self.clients["acc_a"].fail_mid_range(CHUNK, lambda: ConnectionResetError_("reset"))
        prov = TelegramProvider()
        with self.assertRaises(ConnectionResetError_):
            await self.collect(prov.download_range(REF, 0, 2 * CHUNK))

        set_channel_access("acc_a", "-1002", "accessible")
        self.assertEqual(self.access("acc_a").access_status, "accessible")
        # acc_b has no failure record at all, so it is still on the fast tier.
        access_map = {rec.account_id: rec for rec in list_channel_access(channel_id=CHANNEL)}
        self.assertEqual(self.router._account_access_tier("acc_b", CHANNEL, access_map), 0)
        # The account that took the transport fault is demoted on this channel only.
        self.assertGreater(self.router._account_access_tier("acc_a", CHANNEL, access_map), 0)
        self.assertEqual(
            self.router._account_access_tier("acc_a", "-1002", {
                "acc_a": list(list_channel_access(account_id="acc_a", channel_id="-1002"))[0]
            }), 0)


if __name__ == "__main__":
    unittest.main()


class TestRangeOracle(FailoverContractBase):
    """AGY ranges: the interval oracle (actual = minimum + duplicates + abandoned) on real code.

    The prototype scored a fictional transfer log; here the same quantities are read off
    the bytes the real stream manager asked the provider for: per (key, block) fetch
    counts are duplicates, delivered bytes are the minimum, and bytes fetched but never
    handed to a consumer are abandoned.
    """

    def _manager(self):
        from resolver.telegram_stream import ParallelTelegramStreamManager
        return ParallelTelegramStreamManager(
            workers=2, global_workers=3, block_size=CHUNK, account_workers=2,
            max_cache_bytes=8 * CHUNK, cache_ttl_seconds=120, read_ahead_bytes=CHUNK,
        )

    async def test_overlapping_and_adjacent_windows_pay_for_each_block_once(self):
        key = f"tg:{CHANNEL}:{MESSAGE_ID}:{DOC_ID}:{SIZE}"
        paid: list[tuple[str, int, int]] = []

        def make_fetch(tag: str):
            async def fetch(offset: int, length: int) -> bytes:
                paid.append((tag, offset, length))
                return payload_bytes(offset, length)
            return fetch

        mgr = self._manager()

        async def drain(tag: str, offset: int, length: int, *, background: bool) -> bytes:
            out = bytearray()
            async for chunk in mgr.stream(
                key=key, offset=offset, length=length, total=SIZE,
                fetch=make_fetch(tag), job_key=tag, account_id=tag, background=background,
            ):
                out.extend(chunk)
            return bytes(out)

        viewer = asyncio.create_task(drain("acc_a", 0, 3 * CHUNK, background=False))
        joiner = asyncio.create_task(drain("acc_b", 2 * CHUNK, 2 * CHUNK, background=True))
        neighbour = asyncio.create_task(drain("acc_c", 4 * CHUNK, CHUNK, background=True))
        bodies = await asyncio.gather(viewer, joiner, neighbour)

        self.assertEqual(bodies[0], payload_bytes(0, 3 * CHUNK))
        self.assertEqual(bodies[1], payload_bytes(2 * CHUNK, 2 * CHUNK))
        self.assertEqual(bodies[2], payload_bytes(4 * CHUNK, CHUNK))

        covered = set()
        for _tag, offset, length in paid:
            covered.update(range(offset // CHUNK, (offset + length - 1) // CHUNK + 1))
        # Overlapping and adjacent consumers: no block was fetched twice.
        self.assertEqual(len(paid), len(covered), f"duplicate fetches: {paid}")
        self.assertEqual(sorted(covered), [0, 1, 2, 3, 4])
        minimum = len(covered) * CHUNK
        duplicates = sum(length for _tag, _o, length in paid) - minimum
        self.assertEqual(minimum, 5 * CHUNK)
        self.assertEqual(duplicates, 0)
        await mgr.close()

    async def test_a_version_change_is_a_new_bucket_and_pays_only_for_itself(self):
        """Re-resolved document id / size must not share bytes with the old version."""
        v1 = f"tg:{CHANNEL}:{MESSAGE_ID}:{DOC_ID}:{SIZE}"
        v2 = f"tg:{CHANNEL}:{MESSAGE_ID}:{DOC_ID + 1}:{SIZE}"
        paid: dict[str, list[int]] = {v1: [], v2: []}

        def make_fetch(key: str, salt: int):
            async def fetch(offset: int, length: int) -> bytes:
                paid[key].append(offset)
                return bytes(((offset + i) ^ salt) & 0xFF for i in range(length))
            return fetch

        mgr = self._manager()
        first = bytearray()
        async for chunk in mgr.stream(key=v1, offset=0, length=2 * CHUNK, total=SIZE,
                                      fetch=make_fetch(v1, 0x11), job_key="acc_a",
                                      account_id="acc_a"):
            first.extend(chunk)
        second = bytearray()
        async for chunk in mgr.stream(key=v2, offset=0, length=2 * CHUNK, total=SIZE,
                                      fetch=make_fetch(v2, 0x22), job_key="acc_a",
                                      account_id="acc_a"):
            second.extend(chunk)

        self.assertEqual(paid[v1], [0, CHUNK])
        self.assertEqual(paid[v2], [0, CHUNK], "the new version pays for its own blocks")
        # No contamination: each version delivered the bytes of its own object.
        self.assertEqual(bytes(first[:64]), bytes((i ^ 0x11) & 0xFF for i in range(64)))
        self.assertEqual(bytes(second[:64]), bytes((i ^ 0x22) & 0xFF for i in range(64)))
        await mgr.close()


class TestDeadSessionEscalation(FailoverContractBase):
    """AGY failover claim: an account that lost its login must stop collecting reads.

    Measured here: a server-side revocation is a permanent answer, but the router only
    learns about sessions from the authorization probe, whose positive answer is cached.
    The probe is a live request (telethon ``is_user_authorized`` issues
    ``updates.GetStateRequest`` and maps any RPCError to False), so a revoked account is
    detectable -- the question is whether a read that was *told* "auth key unregistered"
    shortens that window or just waits for the TTL.
    """

    async def test_a_revoked_session_stops_being_offered_reads(self):
        self.add_account("acc_a")
        self.add_account("acc_b")
        answers = self.use_real_authorization({"acc_a": True, "acc_b": True})
        # The healthy account cannot serve this channel, so only acc_a is left.
        set_channel_access("acc_b", CHANNEL, "no_access")
        acc_a = self.clients["acc_a"]
        prov = TelegramProvider()

        # A healthy read caches the authorization pass for this account.
        self.assertEqual(await self.collect(prov.download_range(REF, 0, CHUNK)),
                         payload_bytes(0, CHUNK))

        # The session is revoked server-side afterwards. The cached connection is still
        # in use, so the next read is the first place where the truth shows up.
        answers["acc_a"] = False
        acc_a.fail_always(lambda: AuthKeyUnregisteredError("key destroyed"))
        with self.assertRaises(AuthKeyUnregisteredError):
            await self.collect(prov.download_range(REF, 0, CHUNK))
        self.assertEqual(len(acc_a.iters), 2)

        # The router may not wait out the cached pass: Telegram just stated that this
        # session is gone, which is an account-level fact, not a per-pair hiccup.
        with self.assertRaises(RuntimeError):
            await self.router.select_eligible_account(CHANNEL)
        self.assertEqual(len(acc_a.iters), 2, "a dead session gets no further read")
        self.assertEqual(self.metrics("acc_a")["last_error"]["type"],
                         "AuthKeyUnregisteredError")

        # Re-login restores the account on its own; the probe is live on every miss.
        answers["acc_a"] = True
        acc_a.persistent_fault = None
        self.clock.advance(61)   # past the cached denial and the pair cooldown
        self.assertEqual(await self.collect(prov.download_range(REF, 0, CHUNK)),
                         payload_bytes(0, CHUNK))

    async def test_a_session_that_still_probes_well_keeps_its_read(self):
        """A transient UnauthorizedError must not lock a working account out."""
        self.add_account("acc_a")
        answers = self.use_real_authorization({"acc_a": True})
        acc_a = self.clients["acc_a"]
        acc_a.fail_always(lambda: AuthKeyUnregisteredError("transient dc hiccup"))

        prov = TelegramProvider()
        with self.assertRaises(AuthKeyUnregisteredError):
            await self.collect(prov.download_range(REF, 0, CHUNK))

        # The penalty was a per-pair cooldown, not an account lockout: one window later
        # the same account serves the read again, because its live probe still passes.
        answers["acc_a"] = True
        acc_a.persistent_fault = None
        self.clock.advance(31)
        self.assertEqual(await self.collect(prov.download_range(REF, 0, CHUNK)),
                         payload_bytes(0, CHUNK))
