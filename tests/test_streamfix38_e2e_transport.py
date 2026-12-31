"""streamfix38: the transport contract of serve38+tail38+tjoin38, proven on the real request path.

Every case here is a decision the HTTP layer has to get right for one viewer watching one film, and each
is a blocker recorded in ``streamqa38``:

* **B2** — a playback read that carries no session id (an older web client, or a seek whose header was
  dropped) is served the stored file and is remembered by nothing at all: only a viewer that names itself
  qualifies for the view representation, so it can be kept in one byte order across its own requests
  (ttl38 tightened this from "rides whatever the file was published as").
* **B3** — an ``If-Range`` validator the proxy can no longer compare (a process restart, an LRU/TTL
  eviction) must not be answered with a bare 206 the player splices onto stale bytes.
* **B4** — the whole-representation 200 that replaces such a 206 must stay streaming, bounded and
  interruptible; a correct status code is not by itself a safe response on a multi-gigabyte file.
* **B5** — because one URL can carry two byte orders, every playback response has to advertise that it is
  private, uncacheable and session-varying, while nothing outside that route changes.

Nothing is substituted beyond what :mod:`tests.test_serve38_e2e_range` already holds locally: the real
proxy handler, the real provider, the real block manager, a synthetic MP4 in place of Telegram.  The
suite needs the whole ``resolver`` package (telethon, psycopg, fastapi), so it runs in GitHub CI and
never in the hermetic sandbox; the pure decisions it leans on are covered offline in
``tests/test_range_policy.py``, which ``testguard`` can run.
"""
from __future__ import annotations

import asyncio
import os
import time
import unittest
from unittest.mock import patch

from resolver import playback_view
from tests.test_serve38_e2e_range import (BLOCK, CHUNK, DOC_ID, OTHER, REF, SESSION, _Base)

CACHE_CONTROL = "private, no-store"
SESSION_VARY = "X-Playback-Session-Id"


class _Transport(_Base):
    """Shared shorthands for the four contracts, on the fixture's own request path."""

    async def _drain(self, response) -> bytes:
        parts: list[bytes] = []
        async for chunk in response.body_iterator:
            parts.append(chunk)
        return b"".join(parts)

    async def _release_gate(self):
        if self.source.gate is not None:
            self.source.gate.set()

    async def _bound_view(self) -> str:
        """One ordinary watched request: the file becomes a view and this session holds it."""
        status, headers, body, _elapsed, _reads = await self._get(self.start_range)
        self.assertEqual(status, 206)
        self.assertTrue(headers.get("etag"), "a watched playback read was served without a validator")
        self.assertEqual(body, self.virtual()[:self.start_len])
        return headers["etag"]

    def _assert_stored(self, headers: dict, body: bytes) -> None:
        self.assertEqual(body, self.file["bytes"][:self.start_len])
        self.assertIsNone(headers.get("etag"), "a validator was published for a stored response")

    def _assert_uncached(self, headers: dict) -> None:
        self.assertEqual(headers.get("cache-control"), CACHE_CONTROL)
        self.assertIn(SESSION_VARY, headers.get("vary", ""))


# --------------------------------------------------------------------------------------- B2


class TestSessionlessPlaybackKeepsTheRepresentation(_Transport):
    """A reader that cannot name itself is served the stored file, always (streamqa38 B2, ttl38)."""

    async def test_a_seek_without_a_session_id_never_leaves_the_stored_file(self):
        # The old contract here rode an already-published view, which left the reader with no way to be
        # recognised on its next request (ttl38 blocker 1): a binding this module cannot re-read is a
        # splice waiting for a restart, so an unattributed read is now the stored file permanently.
        await self._bound_view()
        begin = self.head_len + 4 * CHUNK
        status, headers, body, _elapsed, _reads = await self._get(self._window(4, 4),
                                                                 session_id=None)
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"),
                         f"bytes {begin}-{begin + 4 * CHUNK - 1}/{self.total}")
        self.assertEqual(
            body, self.file["bytes"][begin:begin + 4 * CHUNK],
            "a read with no session id was handed view bytes it can never be held to")
        self.assertIsNone(headers.get("etag"), "a validator was published for an unbound reader")

    async def test_a_sessionless_read_leaves_nothing_behind_it(self):
        # Nothing is remembered, so nothing can later be mistaken for this reader's binding: the same
        # player returning with a session id is a new viewer, judged as such, and the file it watched
        # unattributed keeps serving stored bytes to it.
        await self._bound_view()
        before = playback_view.view_stats()
        _status, _headers, body, _elapsed, _reads = await self._get(self._window(4, 4),
                                                                   session_id=None)
        self.assertEqual(body, self.file["bytes"][self.head_len + 4 * CHUNK:
                                                 self.head_len + 8 * CHUNK])
        self.assertEqual(playback_view.view_stats(), before,
                         "an unattributed read was given a record of its own")

    async def test_a_sessionless_read_never_starts_a_decision(self):
        # Nobody has judged this file, and an unverified session neither buys a head read nor writes a
        # record of its own (ttl38): it is the stored file, with nothing remembered about the reader.
        status, headers, body, _elapsed, _reads = await self._get(self.start_range, session_id=None)
        self.assertEqual(status, 206)
        self._assert_stored(headers, body)
        self.assertEqual(playback_view.view_stats(),
                         {"file_views": 0, "pins": 0, "retained_bytes": 0, "states": {}})
        self.assertNotIn("|v38:", str(list(self.mgr._cache)),
                         "an unattributed read of an undecided file started moving bytes")

    async def test_a_sessionless_read_never_waits_on_someone_elses_decision(self):
        self.source.gate = asyncio.Event()
        self.source.gate_at = {2 * BLOCK}  # the head block session SESSION is stuck on
        busy = asyncio.create_task(self._get(self.start_range, session_id=SESSION))
        self.addCleanup(self._release_gate)
        await asyncio.sleep(0.05)
        # Up to the gated block, so the only thing that could hold this reader is the decision.  The
        # two of them share a block cache, and waiting for a byte another reader asked for first is
        # correct; waiting for *the verdict* is not.
        probe_end = 2 * BLOCK - 1
        started = time.monotonic()
        response = await self._response(f"bytes=0-{probe_end}", session_id=None)
        self.assertLess(time.monotonic() - started, 1.0,
                        "an undecided sessionless read waited on a decision it does not own")
        self.assertEqual(response.status_code, 206)
        body = await self._drain(response)
        headers = dict(response.headers)
        self.assertEqual(body, self.file["bytes"][:2 * BLOCK])
        self.assertIsNone(headers.get("etag"), "a validator was published for a stored response")
        self.assertEqual(playback_view.view_stats()["states"], {"pending": 1},
                         "a sessionless read settled or took over somebody else's decision")
        self.source.gate.set()
        await busy

    async def test_a_background_read_of_a_viewed_file_stays_on_stored_bytes(self):
        # The ride is for playback only: a scan, a pHash read or a probe must not join a view.
        await self._bound_view()
        for role in ("background", "probe"):
            self.source.requests.clear()
            _status, headers, body, _elapsed, _reads = await self._get(self.start_range, role=role)
            self._assert_stored(headers, body)
            self.assertNotIn("cache-control", headers, f"the {role} path gained playback headers")
            self.assertNotIn("vary", headers, f"the {role} path gained playback headers")

    async def test_a_different_file_keeps_its_own_representation(self):
        # Riding is chosen by verified file identity, so a second document is untouched by the first.
        # Identity is the document, not the length: two variants of one message are two files.
        await self._bound_view()
        self.document.id = DOC_ID + 1
        _status, headers, body, _elapsed, _reads = await self._get(self.start_range, session_id=None)
        self.assertEqual(body, self.file["bytes"][:self.start_len],
                         "a second document was served the first one's byte order")
        self.assertIsNone(headers.get("etag"), "a second document inherited the first one's view")

    async def test_a_sessionless_read_advertises_no_validator_it_cannot_honour(self):
        # It is served the stored file and owns no binding, so there is no representation for an
        # ``If-Range`` token to pin, and handing it one would promise an order it may not be given.
        await self._bound_view()
        begin = self.head_len + 4 * CHUNK
        _status, headers, body, _elapsed, _reads = await self._get(self._window(4, 1),
                                                                  session_id=None)
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK],
                         "an unattributed seek was answered from the view")
        self.assertNotEqual(body, self.virtual()[begin:begin + CHUNK])
        self.assertIsNone(headers.get("etag"))
        self._assert_uncached(headers)


# --------------------------------------------------------------------------------------- B3


class TestALostBindingIsRevalidated(_Transport):
    """A validator the proxy cannot compare is an unknown state, not a licence to send a 206 (B3)."""

    async def test_a_lost_binding_is_revalidated_instead_of_spliced(self):
        etag = await self._bound_view()
        # A total loss (expired/cleared ledger): the player still holds a header the registry no longer has.
        playback_view.reset_state(durable=True)
        status, headers, body, _elapsed, _reads = await self._get(self._window(4, 1), if_range=etag)
        self.assertEqual(
            status, 200,
            "an uncomparable If-Range was answered with a 206 the player splices onto its old bytes")
        self.assertIsNone(headers.get("content-range"))
        self.assertEqual(int(headers["content-length"]), self.total)
        self.assertEqual(body, self.virtual(),
                         "the revalidated whole response was not the representation this file has")
        self.assertEqual(headers.get("etag"), etag,
                         "the view digest of an unchanged file is not reproducible from file identity")

    async def test_repeated_loss_of_the_same_binding_revalidates_identically(self):
        first = await self._bound_view()
        playback_view.reset_state(durable=True)
        _s, headers, body, _e, _r = await self._get(self._window(4, 1), if_range=first)
        self.assertEqual(headers.get("etag"), first)
        playback_view.reset_state(durable=True)
        _s2, headers2, body2, _e2, _r2 = await self._get(self._window(6, 1), if_range=first)
        self.assertEqual(_s2, 200)
        self.assertEqual(headers2.get("etag"), first)
        self.assertEqual(body2, body, "the same file produced two whole representations in one process")

    async def test_a_ram_loss_alone_preserves_the_binding_for_clients_without_if_range(self):
        etag = await self._bound_view()
        playback_view.reset_state()
        self.source.requests.clear()
        begin = self.head_len + 4 * CHUNK
        status, headers, body, _elapsed, reads = await self._get(self._window(4, 1))
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"),
                         f"bytes {begin}-{begin + CHUNK - 1}/{self.total}")
        self.assertEqual(body, self.virtual()[begin:begin + CHUNK],
                         "a narrow seek after RAM loss returned stored bytes to a view watcher")
        self.assertEqual(headers.get("etag"), etag)
        self.assertLessEqual(self.source.bytes_read,
                             min(self.total, playback_view.prefix_budget_bytes()) + CHUNK + 2 * BLOCK)

    async def test_a_wide_seek_after_ram_loss_recovers_without_a_validator(self):
        etag = await self._bound_view()
        playback_view.reset_state()
        self.source.requests.clear()
        begin = self.head_len + 4 * CHUNK
        length = 40 * CHUNK
        self.assertGreater(length, playback_view.SMALL_PROBE_BYTES)
        status, headers, body, _elapsed, reads = await self._get(self._window(4, 40))
        self.assertEqual(status, 206)
        self.assertEqual(body, self.virtual()[begin:begin + length])
        self.assertEqual(headers.get("etag"), etag)

    async def test_an_identity_binding_survives_ram_loss_and_blocks_a_later_wide_seek(self):
        begin = self.head_len + 4 * CHUNK
        _s, headers, body, _e, _r = await self._get(self._window(4, 1))
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK])
        self.assertIsNone(headers.get("etag"))
        playback_view.reset_state()
        _s2, headers2, body2, _e2, _r2 = await self._get(self._window(4, 40))
        self.assertEqual(body2, self.file["bytes"][begin:begin + 40 * CHUNK],
                         "an identity-bound session was switched to the view after RAM loss")
        self.assertIsNone(headers2.get("etag"))

    async def test_a_matching_validator_still_streams_its_range(self):
        # The fix must not blunt the ordinary path: a validator that does match keeps its 206.
        etag = await self._bound_view()
        begin = self.head_len + 4 * CHUNK
        status, headers, body, _e, _r = await self._get(self._window(4, 1), if_range=etag)
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"),
                         f"bytes {begin}-{begin + CHUNK - 1}/{self.total}")
        self.assertEqual(body, self.virtual()[begin:begin + CHUNK])

    async def test_a_cold_range_with_no_validator_is_not_treated_as_a_mismatch(self):
        await self._bound_view()
        status, headers, body, _e, _r = await self._get(self._window(4, 1), if_range=None)
        self.assertEqual(status, 206, "a client that asserted nothing was answered as if it lied")
        self.assertIsNotNone(headers.get("content-range"))
        self.assertEqual(body, self.virtual()[self.head_len + 4 * CHUNK:][:CHUNK])

    async def test_a_stale_validator_never_falls_through_to_raw_bytes(self):
        # B4's protocol correction: a mismatch is a 200 of the current view, never the stored file.
        await self._bound_view()
        status, headers, body, _e, _r = await self._get(self._window(4, 1), if_range='"stale"')
        self.assertEqual(status, 200)
        self.assertEqual(body, self.virtual())
        self.assertNotEqual(body, self.file["bytes"],
                            "a condition change served raw stored bytes under a view representation")


# --------------------------------------------------------------------------------------- B4


class TestTheWholeResponseStaysStreaming(_Transport):
    """The 200 that replaces a contradictory 206 names the whole file, so it must stay bounded (B4)."""

    async def _open_whole_response(self):
        etag = await self._bound_view()
        playback_view.reset_state(durable=True)
        self.source.requests.clear()
        response = await self._response(self._window(4, 1), if_range=etag)
        self.assertEqual(response.status_code, 200)
        headers = dict(response.headers)
        self.assertEqual(headers.get("content-length"), str(self.total))
        self.assertIsNone(headers.get("content-range"))
        return response

    async def test_the_whole_response_is_opened_not_read(self):
        response = await self._open_whole_response()
        self.assertTrue(hasattr(response, "body_iterator"))
        self.assertLess(self.source.bytes_read, self.total // 4,
                        f"answering one seek read {self.source.bytes_read} of {self.total} bytes")
        self.assertLessEqual(len(self.source.requests), 4,
                             f"opening a whole response issued {len(self.source.requests)} reads")

    async def test_an_abandoned_whole_response_stops_reading_at_once(self):
        response = await self._open_whole_response()
        got = b""
        async for chunk in response.body_iterator:
            got += chunk
            if len(got) >= BLOCK:
                break
        after = len(self.source.requests)
        await response.body_iterator.aclose()
        for _ in range(6):
            await asyncio.sleep(0.02)
        self.assertEqual(len(self.source.requests), after,
                         "the source kept pulling a body nobody is reading")
        self.assertEqual(got, self.virtual()[:len(got)])

    async def test_a_restarted_whole_response_produces_the_same_bytes(self):
        response = await self._open_whole_response()
        got = b""
        async for chunk in response.body_iterator:
            got += chunk
            if len(got) >= 3 * BLOCK:
                break
        await response.body_iterator.aclose()
        _s, _h, body, _e, _r = await self._get(f"bytes=0-{len(got) - 1}")
        self.assertEqual(body, got, "an interrupted whole response restarted on different bytes")

    async def test_a_small_query_does_not_pay_for_a_full_probe(self):
        await self._bound_view()
        self.source.requests.clear()
        status, _headers, body, _elapsed, reads = await self._get("bytes=0-4095")
        self.assertEqual(status, 206)
        self.assertEqual(body, self.virtual()[:4096])
        self.assertEqual(self.source.bytes_read, 0,
                         f"a 4 KiB window inside the head read the source: {reads}")


class TestOneViewersStallDoesNotDenyTheFile(_Transport):
    """B6: a same-session wait that gives up binds that session, it does not un-decide the file."""

    async def test_a_vetoed_wait_keeps_the_proved_view_for_everybody_else(self):
        with patch.dict(os.environ, {playback_view.FLAG_DECIDE_WAIT: "0"}):
            self.source.gate = asyncio.Event()
            self.source.gate_at = {2 * BLOCK}  # the head block the deciding read is waiting on
            owner = asyncio.create_task(self._get(self.start_range, session_id=SESSION))
            self.addCleanup(self._release_gate)
            await asyncio.sleep(0.02)
            # The session's second connection refuses to block on the decision, so it takes stored
            # bytes now.  That is a fact about this viewer, not about the file.
            _s, headers, body, _e, _r = await self._get(f"bytes=0-{BLOCK - 1}", session_id=SESSION)
            self.assertEqual(body, self.file["bytes"][:BLOCK],
                             "the connection that stopped waiting was handed reordered bytes")
            self.assertIsNone(headers.get("etag"))
            self.source.gate.set()
            _s2, owner_headers, owner_body, _e2, _r2 = await owner
        self.assertEqual(owner_body, self.file["bytes"][:self.start_len],
                         "the claimant must keep its own session on the bytes it is already serving")
        self.assertEqual(
            playback_view.view_stats()["states"], {"layout": 1},
            "one viewer's stalled wait changed the whole file's verdict, denying the view for the "
            "lifetime of the registry entry")
        self.assertIsNotNone(owner_headers.get("cache-control"))
        self.source.requests.clear()
        _s3, headers3, body3, _e3, _r3 = await self._get(self.start_range, session_id=OTHER)
        self.assertEqual(body3, self.virtual()[:self.start_len],
                         "a second viewer of the same file was served bytes the decision rejected")
        self.assertEqual(headers3.get("etag"), playback_view.session_etag(
            ref=REF, total=self.total, session_id=OTHER))

    async def test_the_stalled_session_never_sees_two_byte_orders(self):
        # The session that vetoed stays on stored bytes afterwards: the binding, not the flag, holds it.
        with patch.dict(os.environ, {playback_view.FLAG_DECIDE_WAIT: "0"}):
            self.source.gate = asyncio.Event()
            self.source.gate_at = {2 * BLOCK}
            owner = asyncio.create_task(self._get(self.start_range, session_id=SESSION))
            self.addCleanup(self._release_gate)
            await asyncio.sleep(0.02)
            _s, _h, first, _e, _r = await self._get(f"bytes=0-{BLOCK - 1}", session_id=SESSION)
            self.source.gate.set()
            await owner
            self.source.requests.clear()
            _s2, _h2, second, _e2, _r2 = await self._get(self._window(2, 2), session_id=SESSION)
        self.assertEqual(first, self.file["bytes"][:BLOCK])
        self.assertEqual(second, self.file["bytes"][self.head_len + 2 * CHUNK:self.head_len + 4 * CHUNK],
                         "a session that started stored was switched to the view underneath itself")


# --------------------------------------------------------------------------------------- B5



class TestPlaybackResponsesAreCacheInvisible(_Transport):
    """One URL, two possible byte orders: the response has to say so (streamqa38 B5)."""

    async def test_a_viewed_range_advertises_no_store_and_vary(self):
        etag = await self._bound_view()
        _s, headers, _b, _e, _r = await self._get(self._window(4, 1), if_range=etag)
        self._assert_uncached(headers)
        self.assertEqual(headers.get("etag"), etag)

    async def test_a_stored_range_of_a_viewed_file_says_the_same(self):
        # Both representations share the URL, so both must refuse to be cached, not only the view.
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "true"}):
            _s, headers, _b, _e, _r = await self._get(self.start_range, role="background")
            self.assertNotIn("cache-control", headers)
        _s, headers, _b, _e, _r = await self._get(self.start_range)
        self._assert_uncached(headers)

    async def test_the_whole_response_advertises_them_too(self):
        etag = await self._bound_view()
        playback_view.reset_state(durable=True)
        _s, headers, _b, _e, _r = await self._get(self._window(4, 1), if_range=etag)
        self._assert_uncached(headers)

    async def test_a_head_request_advertises_them_without_reading_the_file(self):
        etag = await self._bound_view()
        self.source.requests.clear()
        _s, headers, body, _e, reads = await self._get(self.start_range, method="HEAD")
        self.assertEqual(body, b"")
        self.assertEqual(reads, [])
        self._assert_uncached(headers)
        self.assertEqual(headers.get("etag"), etag)

    async def test_a_second_session_of_the_same_file_is_bound_to_the_same_validator(self):
        etag = await self._bound_view()
        _s, headers, body, _e, _r = await self._get(self.start_range, session_id=OTHER)
        self.assertEqual(headers.get("etag"), etag,
                         "two viewers of one file were offered two representations of it")
        self.assertEqual(body, self.virtual()[:self.start_len])

    async def test_with_the_flag_off_no_playback_header_is_added(self):
        # The regression guard for B5: off is the shipped response, byte for byte, header for header.
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            _s, headers, body, _e, _r = await self._get(self.start_range)
            self._assert_stored(headers, body)
            self.assertNotIn("cache-control", headers)
            self.assertNotIn("vary", headers)
            _s2, head_headers, _b2, _e2, _r2 = await self._get(None, method="HEAD")
            self.assertNotIn("cache-control", head_headers)
            self.assertNotIn("vary", head_headers)


if __name__ == "__main__":
    unittest.main()
