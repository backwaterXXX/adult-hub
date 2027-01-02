"""gate38r: the representation contract of the MP4 view, proven on the real Range path.

``gate38r-result.md`` turned the branch down for four reasons.  Each one is a question about what a
viewer is handed for one file, so each is answered here on the shipping request path — the real proxy
handler, the real provider, the real block manager, a synthetic MP4 in place of Telegram, exactly as
``tests/test_serve38_e2e_range.py`` holds them locally:

* **B1** — the new ``If-Range`` policy ran before the flag was consulted.  With ``MP4_VIEW_ENABLED=false``
  a conditioned seek became a whole-file 200 on a route that serves no view at all: off has to be 0.8.37
  byte for byte, validator present or not.
* **B2** — a process that lost a session's pin and the file's decision (a restart, TTL/LRU pressure)
  answered that viewer's next seek from the stored file: raw 206 bytes delivered after view bytes, inside
  one playback.
* **B3** — a playback read that names no session was served stored bytes, the file was decided afterwards,
  and the *same* reader's next request got the view.  The same flip, with no validator able to stop it,
  because a reader this module cannot attribute is never given one.  ttl38 closed this at its root: such a
  reader is served the stored file for good and gets no record, so the flip it complained about has no
  second half.
* **B4** — a binding and the digest published for it were two independent LRU indexes, so an eviction could
  leave a validator that no longer named any remembered byte order, and a matching ``If-Range`` then
  authorised the spliced 206 the policy exists to prevent.

The suite needs the whole ``resolver`` package (telethon, psycopg, fastapi), so it runs in GitHub CI and
never in the hermetic sandbox; the pure decisions it leans on are covered offline in
``tests/test_range_policy.py``.
"""
from __future__ import annotations

import fcntl
import os
import unittest
from unittest.mock import patch

from resolver import playback_view
from tests.test_serve38_e2e_range import (BLOCK, CHUNK, OTHER, REF, SESSION, _Base)

#: A validator the proxy could only have published for a view, and one this fixture could never produce.
FOREIGN = '"v38-0123456789abcdef"'


class _Fix(_Base):
    """Shorthands for the four cases: one watched request, and the record that backs it."""

    async def _bound_view(self) -> str:
        """One ordinary watched request: the file becomes a view and this session holds it."""
        status, headers, body, _elapsed, _reads = await self._get(self.start_range)
        self.assertEqual(status, 206)
        self.assertEqual(body, self.virtual()[:self.start_len])
        self.assertTrue(headers.get("etag"), "a watched playback read was served without a validator")
        return headers["etag"]

    def _session_bucket(self, session_id: str = SESSION) -> tuple:
        """The viewer's own record, read back out of the registry by its session half.

        Taken from the registry rather than rebuilt, because the file key is the provider's cache key: a
        test that recomputed it would be asserting against its own guess instead of against production.
        """
        for bucket_key in playback_view._REGISTRY._bindings:
            if bucket_key[0] == session_id:
                return bucket_key
        raise AssertionError(f"nothing is recorded for session {session_id}")

    # ------------------------------------------------------------------ ledger faults

    def _ledger_path(self) -> str:
        return str(playback_view.binding_store.binding_path())

    def _corrupt_ledger(self) -> None:
        """The shape a truncated write, a foreign file or a restored stale volume has.

        Written after ``reset_state``, so the durable record is the only thing the process could read and
        the read is the failure under test, not a cache the test happened to leave warm.
        """
        with open(self._ledger_path(), "wb") as handle:
            handle.write(b'{"v": 1, "scopes": {"00000000000000000000000000000000": ')

    def _refuse_ledger_writes(self):
        """Durable reads keep answering; only the atomic replace fails — the shape of ledger38 B."""
        return patch.object(
            playback_view.binding_store, "_write_locked",
            side_effect=playback_view.binding_store.BindingStoreError("binding ledger write failed"))


# --------------------------------------------------------------------------------------------- B1


class TestFlagOffKeepsTheShippedRange(_Base):
    """B1: switched off, a conditioned seek is the seek 0.8.37 answered — a 206, not a whole file."""

    flag = "false"

    async def test_a_seek_conditioned_on_an_unknown_validator_still_gets_its_206(self):
        begin = self.head_len + 4 * CHUNK
        status, headers, body, _elapsed, _reads = await self._get(self._window(4, 1),
                                                                  if_range=FOREIGN)
        self.assertEqual(status, 206,
                         "with the feature off a Range became a whole-representation 200, so a player "
                         "seeking into a multi-gigabyte file starts the file over")
        self.assertEqual(headers.get("content-range"),
                         f"bytes {begin}-{begin + CHUNK - 1}/{self.total}")
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK])

    async def test_the_off_response_is_the_shipped_one_with_or_without_a_validator(self):
        plain_status, plain_headers, plain_body, _e, plain_reads = await self._get(self._window(4, 8))
        self.source.requests.clear()
        cond_status, cond_headers, cond_body, _e2, cond_reads = await self._get(
            self._window(4, 8), if_range=FOREIGN)
        self.assertEqual(cond_status, plain_status)
        self.assertEqual(cond_headers, plain_headers,
                         "the flag-off response gained a header the shipped one does not send")
        self.assertEqual(cond_body, plain_body)
        self.assertEqual(cond_reads, plain_reads,
                         "a validator changed what the provider was asked for with the feature off")
        self.assertEqual(playback_view.view_stats(),
                         {"file_views": 0, "pins": 0, "retained_bytes": 0, "states": {}})

    async def test_a_head_request_conditioned_the_same_way_changes_nothing(self):
        # The fallback also runs on the HEAD branch of the shipped code, so off has to silence it there.
        plain = await self._get(self.start_range, method="HEAD")
        self.source.requests.clear()
        conditioned = await self._get(self.start_range, method="HEAD", if_range=FOREIGN)
        self.assertEqual(conditioned[0], plain[0])
        self.assertEqual(conditioned[1], plain[1],
                         "the flag-off HEAD gained a header the shipped one does not send")
        self.assertEqual(conditioned[2], b"")
        self.assertEqual(conditioned[4], [], "a HEAD read the file")
        self.assertIsNone(conditioned[1].get("etag"))


# ------------------------------------------------------------------------------- B1 and B2, on


class TestThePolicyOnlyReachesTheRouteThatNamesAValidator(_Fix):
    """The fallback belongs where a validator can exist: a named session, playing, with the flag on."""

    async def test_a_role_that_never_sees_a_view_keeps_its_range(self):
        await self._bound_view()
        begin = self.head_len + 4 * CHUNK
        for role in ("background", "probe"):
            _status, headers, body, _e, _r = await self._get(self._window(4, 1), role=role,
                                                             if_range=FOREIGN)
            self.assertEqual(headers.get("content-range"),
                             f"bytes {begin}-{begin + CHUNK - 1}/{self.total}",
                             f"a {role} scan was turned into a whole-file transfer")
            self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK])
            self.assertNotIn("cache-control", headers, f"the {role} path gained playback headers")

    async def test_a_read_that_names_no_session_keeps_its_range(self):
        # Nobody was ever handed a token for this route, so a token cannot be checked against anything;
        # treating it as a mismatch would tax an anonymous seek with the whole file.  The bytes are the
        # stored file: an unattributed reader qualifies for no representation at all (ttl38), so there is
        # nothing this request could splice onto.
        await self._bound_view()
        begin = self.head_len + 4 * CHUNK
        status, headers, body, _e, _r = await self._get(self._window(4, 1), session_id=None,
                                                        if_range=FOREIGN)
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK],
                         "an unattributed seek was handed a view it cannot be bound to")
        self.assertIsNone(headers.get("etag"))


# --------------------------------------------------------------------------------------------- B2


class TestAReconnectingSeekIsNotGuessedAt(_Fix):
    """B2: a process that forgot the stream must recover its order from the file, not from a guess."""

    async def test_a_wide_seek_after_a_lost_binding_comes_back_as_view_bytes(self):
        etag = await self._bound_view()
        playback_view.reset_state()
        self.source.requests.clear()
        chunks = 40
        self.assertGreater(chunks * CHUNK, playback_view.SMALL_PROBE_BYTES,
                           "the window stopped being one that can carry a verdict")
        begin = self.head_len + 4 * CHUNK
        status, headers, body, _elapsed, _reads = await self._get(self._window(4, chunks))
        self.assertEqual(status, 206, "the reconnecting viewer was handed a whole-file 200 instead")
        self.assertEqual(headers.get("content-range"),
                         f"bytes {begin}-{begin + chunks * CHUNK - 1}/{self.total}")
        self.assertEqual(
            body, self.virtual()[begin:begin + chunks * CHUNK],
            "a seek into a file this process had forgotten was answered from the stored file, splicing "
            "two byte orders into one playback")
        self.assertNotEqual(body, self.file["bytes"][begin:begin + chunks * CHUNK])
        self.assertEqual(headers.get("etag"), etag,
                         "the recovered representation is not the one the viewer was originally given")
        self.assertLessEqual(self.source.bytes_read, len(body) + 3 * BLOCK,
                             f"recovering the order cost {self.source.bytes_read} bytes for a"
                             f" {len(body)} byte window: the view was paid for twice")

    async def test_a_recovered_order_holds_for_the_rest_of_that_viewers_stream(self):
        await self._bound_view()
        playback_view.reset_state()
        _s, _h, first, _e, _r = await self._get(self._window(4, 40))
        self.assertEqual(first, self.virtual()[self.head_len + 4 * CHUNK:][:40 * CHUNK])
        _s2, _h2, second, _e2, _r2 = await self._get(self._window(60, 3))
        self.assertEqual(second, self.virtual()[self.head_len + 60 * CHUNK:][:3 * CHUNK],
                         "the viewer was moved back to stored bytes after the request that recovered them")

    async def test_a_fresh_viewer_of_the_same_file_sees_the_same_bytes(self):
        # The recovery is the file's verdict, not a memory of the dropped session: a viewer who starts
        # now and the reconnecting one who started before the restart are served one representation.
        etag = await self._bound_view()
        playback_view.reset_state()
        _s, _h, joined, _e, _r = await self._get(self._window(4, 40))
        _s2, headers2, fresh, _e2, _r2 = await self._get(self.start_range, session_id=OTHER)
        self.assertEqual(fresh, self.virtual()[:self.start_len])
        self.assertEqual(headers2.get("etag"), etag)
        self.assertEqual(joined[:CHUNK], fresh[self.head_len + 4 * CHUNK:self.head_len + 5 * CHUNK])

    async def test_pressure_on_the_records_does_not_drop_the_order_a_viewer_is_watching(self):
        etag = await self._bound_view()
        registry = playback_view._REGISTRY
        with patch.dict(os.environ, {playback_view.FLAG_MAX_PINS: "2"}):
            for n in range(10):
                registry.pin(playback_view._pin_key(f"crowd{n}", ref=REF, file_key=f"tg:other:{n}",
                                                    total=self.total), playback_view._IDENTITY)
        self.assertLessEqual(len(registry._bindings), 2, "the records stopped being bounded")
        self.assertEqual(playback_view.session_etag(ref=REF, total=self.total, session_id=SESSION),
                         etag, "an eviction forgot the order of a stream still being served")
        begin = self.head_len + 4 * CHUNK
        _s, _h, body, _e, _r = await self._get(self._window(4, 1))
        self.assertEqual(body, self.virtual()[begin:begin + CHUNK])

    async def test_a_narrow_seek_after_a_lost_binding_recovers_the_view(self):
        """B2 with durable identity: a narrow seek after RAM loss rebuilds the bound view in the foreground.

        The durable session record says this viewer was already served the view digest; a client
        without ``If-Range`` asking for one chunk after a restart must not be handed stored bytes.
        The recovery is paid from the same bounded prefix budget as any first decision, only on the
        request that needs it, never as a background prefetch.
        """
        etag = await self._bound_view()
        playback_view.reset_state()
        self.source.requests.clear()
        status, headers, body, _e, reads = await self._get(self._window(4, 1))
        begin = self.head_len + 4 * CHUNK
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("content-range"),
                         f"bytes {begin}-{begin + CHUNK - 1}/{self.total}")
        self.assertEqual(body, self.virtual()[begin:begin + CHUNK],
                         "a narrow seek after RAM loss was answered from the stored file")
        self.assertNotEqual(body, self.file["bytes"][begin:begin + CHUNK])
        self.assertEqual(headers.get("etag"), etag)
        head_budget = min(self.total, playback_view.prefix_budget_bytes())
        self.assertLessEqual(self.source.bytes_read, head_budget + CHUNK + 2 * BLOCK,
                             f"a narrow recovery cost {self.source.bytes_read} B")

    async def test_a_fresh_narrow_seek_buys_no_head_read_and_stays_stored(self):
        """A narrow request with no durable binding is still the shipped stored read."""
        self.source.requests.clear()
        status, headers, body, _e, reads = await self._get(self._window(4, 1))
        begin = self.head_len + 4 * CHUNK
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(playback_view.view_stats()["file_views"], 0)
        self.assertLessEqual(self.source.bytes_read, CHUNK + 2 * BLOCK,
                             "a fresh narrow seek went hunting for a head it cannot fit in its window")

    async def test_a_persisted_identity_binding_keeps_a_wide_seek_on_stored_bytes(self):
        """A session first handed stored bytes remains stored after RAM loss, even for a wide seek."""
        begin = self.head_len + 4 * CHUNK
        status, headers, body, _e, _r = await self._get(self._window(4, 1))
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK])
        self.assertIsNone(headers.get("etag"))
        playback_view.reset_state()
        _s2, headers2, body2, _e2, _r2 = await self._get(self._window(4, 40))
        self.assertEqual(body2, self.file["bytes"][begin:begin + 40 * CHUNK],
                         "a session served stored bytes was moved onto the view after RAM loss")
        self.assertIsNone(headers2.get("etag"))
        self.assertNotIn("layout", playback_view.view_stats()["states"],
                         "a durable stored binding still let the file decide a view for this session")


# --------------------------------------------------------------------------------------------- B3


class TestAReaderWithNoSessionIsNeverBound(_Fix):
    """B3, closed by ttl38: a reader that cannot name itself is the stored file, and nothing is kept.

    The old answer here bound an anonymous bucket to whatever its first read landed on, which fixed the
    flip only by inventing a viewer that could never be recognised again — so the record was unreachable
    after a restart, unvalidated by construction, and the reader could still be moved between two of its
    own requests.  With no binding and no view bytes there is nothing to flip.
    """

    async def test_a_decision_published_after_it_cannot_move_it(self):
        status, headers, body, _e, _r = await self._get(self.start_range, session_id=None)
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][:self.start_len])
        self.assertIsNone(headers.get("etag"))
        stats = playback_view.view_stats()
        self.assertEqual(stats["file_views"], 0, "an unattributed read started a decision")
        self.assertEqual(stats["states"], {})
        self.assertEqual(stats["pins"], 0, "an unattributed read was given a binding")

        await self._bound_view()
        self.assertEqual(playback_view.view_stats()["states"], {"layout": 1})
        _s2, headers2, body2, _e2, _r2 = await self._get(self.start_range, session_id=None)
        self.assertEqual(
            body2, self.file["bytes"][:self.start_len],
            "a reader that cannot be attributed was moved onto the view once the file had decided")
        self.assertNotEqual(body2, self.virtual()[:self.start_len])
        self.assertIsNone(headers2.get("etag"))
        self.assertEqual(playback_view.view_stats()["pins"], 1,
                         "the anonymous reader left a record behind, so a later read of it could be moved")

    async def test_a_seek_of_an_already_viewed_file_stays_on_the_stored_file(self):
        # Superseded contract (ttl38): this case used to demand the view, on the reasoning that one file
        # must keep one byte order on this route.  That reasoning held only for a viewer the proxy can
        # recognise on its next request; an anonymous one cannot be shown the view without a binding, and
        # an unbound view is what B2 and B3 were both about.
        await self._bound_view()
        self.source.requests.clear()
        begin = self.head_len + 4 * CHUNK
        _s, headers, body, _e, _r = await self._get(self._window(4, 4), session_id=None)
        self.assertEqual(body, self.file["bytes"][begin:begin + 4 * CHUNK],
                         "an unattributed seek was handed view bytes it owns no record of")
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(playback_view.view_stats()["states"], {"layout": 1})
        self.assertEqual(playback_view.view_stats()["pins"], 1,
                         "the anonymous read added a record of its own")

    async def test_a_second_document_of_the_ref_is_not_covered_by_the_firsts_verdict(self):
        await self._bound_view()
        self.document.id = self.document.id + 1
        _s, headers, body, _e, _r = await self._get(self.start_range, session_id=None)
        self.assertEqual(body, self.file["bytes"][:self.start_len])
        self.assertIsNone(headers.get("etag"))

    async def test_nothing_about_it_reaches_the_durable_ledger(self):
        # The ledger is what a binding is worth after a restart, and an anonymous reader has no binding to
        # persist: writing one would be the restart splice this whole file is about, with no session left
        # to honour it.
        _s, headers, body, _e, _r = await self._get(self.start_range, session_id=None)
        self.assertEqual(body, self.file["bytes"][:self.start_len])
        self.assertIsNone(headers.get("etag"))
        self.assertFalse(os.path.exists(self._ledger_path()),
                         "an unattributed reader was written into the durable ledger")
        await self._bound_view()
        _s2, headers2, body2, _e2, _r2 = await self._get(self.start_range, session_id=None)
        self.assertEqual(body2, self.file["bytes"][:self.start_len])
        self.assertIsNone(headers2.get("etag"))

    async def test_a_restart_changes_nothing_for_a_reader_it_cannot_name(self):
        await self._bound_view()
        playback_view.reset_state(durable=True)
        _s, headers, body, _e, _r = await self._get(self.start_range, session_id=None)
        self.assertEqual(body, self.file["bytes"][:self.start_len])
        self.assertIsNone(headers.get("etag"))
        self.assertEqual(playback_view.view_stats()["pins"], 0,
                         "an anonymous read created a binding out of nothing")


# --------------------------------------------------------------------------------------------- B4


class TestOneRecordPerViewer(_Fix):
    """B4: a validator and the binding it describes are one record, so neither can outlive the other."""

    async def test_an_unattributed_viewer_gets_no_record_and_no_token(self):
        # Was "gets a record": an unattributable bucket (ttl38 blocker 1) could only ever be honoured in
        # RAM, so the record was a promise the next request could not keep.  No token and no record is
        # the honest pair — the reader is served the stored file, which needs neither.
        await self._bound_view()
        before = playback_view.view_stats()["pins"]
        # The stored comparison is the slice the request actually asked for — four chunks into the
        # payload, where the view would hand out a different chunk than the file does.
        begin = self.head_len + 4 * CHUNK
        _s, headers, body, _e, _r = await self._get(self._window(4, 1), session_id=None)
        self.assertIsNone(headers.get("etag"),
                          "a token was offered for an order the proxy cannot attribute to anybody")
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK])
        self.assertNotEqual(body, self.virtual()[begin:begin + CHUNK],
                            "an unattributed seek was handed view bytes at its own address")
        self.assertEqual(playback_view.view_stats()["pins"], before)
        self.assertNotIn(None, [bucket_key[0] for bucket_key in playback_view._REGISTRY._bindings])

    async def test_forgetting_the_binding_forgets_the_validator_published_for_it(self):
        await self._bound_view()
        registry = playback_view._REGISTRY
        registry.unpin(self._session_bucket())
        self.assertIsNone(playback_view.session_etag(ref=REF, total=self.total, session_id=SESSION),
                          "a digest survived the record it was read out of")
        self.assertFalse(registry._variants.get((SESSION, REF, self.total)),
                         "the derived index kept a bucket that no longer exists")

    async def test_a_validator_cannot_be_revived_once_its_record_is_gone(self):
        etag = await self._bound_view()
        registry = playback_view._REGISTRY
        bucket_key = self._session_bucket()
        file_key = bucket_key[2]
        registry.unpin(bucket_key)
        self.assertIsNone(playback_view.bound_digest(ref=REF, file_key=file_key, total=self.total,
                                                     session_id=SESSION))
        self.assertIsNone(playback_view.session_etag(ref=REF, total=self.total, session_id=SESSION),
                          "a digest stayed readable after the record that produced it left")
        status, headers, body, _e, _r = await self._get(self._window(4, 1), if_range=etag)
        self.assertEqual(status, 200, "a validator whose record had been evicted was honoured with a 206")
        self.assertIsNone(headers.get("content-range"))
        self.assertEqual(body, self.virtual(), "the whole response was not the file's own representation")
        self.assertEqual(headers.get("etag"), etag,
                         "a revalidated response restated a token the file does not support")

    async def test_a_file_the_process_cannot_remember_is_still_never_spliced(self):
        # The shape gate38r named: no binding, no view, and a client holding the header it was given.
        etag = await self._bound_view()
        registry = playback_view._REGISTRY
        bucket_key = self._session_bucket()
        file_key = bucket_key[2]
        registry.unpin(bucket_key)
        registry._views.clear()
        registry._retained = 0
        self.assertIsNone(playback_view.bound_digest(ref=REF, file_key=file_key, total=self.total,
                                                     session_id=SESSION))
        status, headers, body, _e, _r = await self._get(self._window(4, 1), if_range=etag)
        self.assertEqual(status, 200, "an unremembered order was answered with raw partial bytes")
        self.assertIsNone(headers.get("content-range"))
        self.assertEqual(body, self.virtual(),
                         "a file that had to be judged again was handed back as the stored order")
        self.assertNotEqual(body, self.file["bytes"])

    async def test_two_documents_of_one_ref_that_disagree_publish_no_token(self):
        etag = await self._bound_view()
        registry = playback_view._REGISTRY
        variant = playback_view.FileView(SESSION)
        registry.publish(playback_view.file_identity(ref=REF, file_key="tg:variant:0",
                                                     total=self.total),
                         variant, state="layout", digest="fedcba9876543210")
        registry.pin(playback_view._pin_key(SESSION, ref=REF, file_key="tg:variant:0",
                                            total=self.total), variant)
        self.assertIsNone(playback_view.session_etag(ref=REF, total=self.total, session_id=SESSION),
                          "one token was offered for two representations of one (session, ref, size)")
        status, _h, body, _e, _r = await self._get(self._window(4, 1), if_range=etag)
        self.assertEqual(status, 200, "a token whose file identity is in dispute was answered with a 206")
        self.assertEqual(body, self.virtual(), "the dispute was settled in favour of the stored file")


class TestDurableBindingFailsClosed(_Fix):
    """B2 durable security: an unreadable/unwritable ledger never lets view bytes out unbound."""

    async def test_a_view_that_cannot_be_persisted_is_not_served(self):
        from fastapi import HTTPException
        blocked = os.path.join(self.binding_dir, "as-directory")
        os.makedirs(blocked)
        with patch.dict(os.environ, {
            playback_view.binding_store.FLAG_BINDING_PATH: blocked,
        }):
            playback_view.reset_state()
            self.source.requests.clear()
            with self.assertRaises(HTTPException) as caught:
                await self._get(self.start_range)
        # ledger38 B tightened this contract: the stored fall-back used to be the second fail-open,
        # because the session was then bound to identity in RAM only, and the next request after a
        # restart judged the file from scratch and handed the viewer view bytes under stored ones.  A
        # binding that cannot be recorded now refuses the request instead of answering it.
        self.assertEqual(caught.exception.status_code, 502,
                         "an unrecordable binding fell through to bytes instead of refusing them")
        self.assertEqual(self.source.bytes_read, 0,
                         "the refused request still fetched file bytes it never sent")
        self.assertEqual(playback_view.view_stats()["pins"], 0,
                         "a binding the ledger could not keep was remembered in RAM")

    async def test_a_bound_view_that_cannot_be_reproduced_is_not_replaced_by_stored_bytes(self):
        from fastapi import HTTPException
        etag = await self._bound_view()
        bucket = self._session_bucket()
        # A durable record whose digest no longer matches the file bytes after a restart.
        playback_view._REGISTRY.unpin(bucket)
        playback_view._REGISTRY._views.clear()
        playback_view._REGISTRY._retained = 0
        file_hash = playback_view.binding_store.file_key_hash(bucket[1], bucket[2], int(bucket[3]))
        scope = playback_view.binding_store.scope_key(bucket[0], bucket[1], int(bucket[3]))
        playback_view.binding_store.bind(scope, file_hash, "0000000000000000")
        playback_view.reset_state()
        self.source.requests.clear()
        with self.assertRaises(HTTPException) as caught:
            await self._get(self._window(4, 1), if_range=etag)
        self.assertEqual(caught.exception.status_code, 502,
                         "an unreproducible durable binding fell through to stored bytes")
        self.assertLessEqual(
            self.source.bytes_read,
            min(self.total, playback_view.prefix_budget_bytes()) + 2 * BLOCK,
            "an unreproducible binding read more than the bounded foreground head")


class TestTheDurableLedgerFaultIsNotAnAnswer(_Fix):
    """ledger38 A/B: a broken ledger is a fault, not the absence of a binding, on a seek with no If-Range.

    ``final38r-result.md`` confirmed two fail-opens on the restart path.  Both are proven here the way a
    player hits them: a session that had already been served bytes, a process restart, and the next seek
    sent without ``If-Range`` (nothing the ``If-Range`` policy can catch).  The provider read counter is
    part of every assertion, because a refusal that still fetched the file is a stall, not a fix.
    """

    # ------------------------------------------------------------------------------------- A: read

    async def test_an_unreadable_ledger_refuses_a_narrow_seek_after_a_restart(self):
        from fastapi import HTTPException
        await self._bound_view()
        playback_view.reset_state()
        self._corrupt_ledger()
        self.source.requests.clear()
        with self.assertRaises(HTTPException) as caught:
            await self._get(self._window(4, 1))
        self.assertEqual(caught.exception.status_code, 502,
                         "an unreadable ledger was read as 'no binding', so a seek without If-Range "
                         "answered a view watcher from the stored file")
        self.assertEqual(self.source.bytes_read, 0,
                         "the refused narrow seek still read the file to answer it")
        self.assertEqual(playback_view.view_stats()["pins"], 0,
                         "the refusal installed a binding no ledger backs")

    async def test_an_unreadable_ledger_refuses_a_wide_seek_after_a_restart(self):
        from fastapi import HTTPException
        await self._bound_view()
        playback_view.reset_state()
        self._corrupt_ledger()
        self.source.requests.clear()
        with self.assertRaises(HTTPException) as caught:
            await self._get(self._window(4, 40))
        self.assertEqual(caught.exception.status_code, 502,
                         "a wide seek without If-Range judged the file from scratch while the ledger "
                         "that recorded its answer was unreadable")
        self.assertEqual(self.source.bytes_read, 0,
                         "the refused wide seek bought a head read for a request that sent no bytes")

    async def test_a_ledger_whose_lock_will_not_free_refuses_the_seek_after_a_restart(self):
        # The second cause final38r named: not corruption but the 0.25 s lock budget running out.
        from fastapi import HTTPException
        await self._bound_view()
        playback_view.reset_state()
        handle = os.open(self._ledger_path() + ".lock", os.O_CREAT | os.O_RDWR, 0o660)
        self.addCleanup(os.close, handle)
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            self.source.requests.clear()
            with self.assertRaises(HTTPException) as caught:
                await self._get(self._window(4, 1))
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
        self.assertEqual(caught.exception.status_code, 502,
                         "a busy ledger lock was treated as the absence of a binding")
        self.assertEqual(self.source.bytes_read, 0,
                         "a timed-out lock still cost the source a read")

    async def test_a_broken_ledger_still_changes_nothing_with_the_switch_off(self):
        # Activation safety: the refusal belongs to the view path, so 0.8.37 bytes stay 0.8.37 bytes.
        await self._bound_view()
        playback_view.reset_state()
        self._corrupt_ledger()
        status, headers, body, _e, _r = await self._stored(self._window(4, 1))
        begin = self.head_len + 4 * CHUNK
        self.assertEqual(status, 206)
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK],
                         "with the feature off a broken ledger changed the served bytes")
        self.assertIsNone(headers.get("etag"))

    # -------------------------------------------------------------------------------- B: identity

    async def test_an_unwritable_identity_record_refuses_the_stored_seek(self):
        from fastapi import HTTPException
        self.source.requests.clear()
        with self._refuse_ledger_writes():
            with self.assertRaises(HTTPException) as caught:
                await self._get(self._window(4, 1))
        self.assertEqual(caught.exception.status_code, 502,
                         "stored bytes went out on an identity fact the ledger could not keep")
        self.assertEqual(self.source.bytes_read, 0,
                         "the refused request still fetched the bytes it did not send")
        self.assertEqual(playback_view.view_stats()["pins"], 0,
                         "an unpersistable identity was remembered in RAM only")
        self.assertFalse(os.path.exists(self._ledger_path()),
                         "a request that was refused still left a durable record behind")

    async def test_a_refused_identity_leads_to_one_clean_representation_after_the_restart(self):
        """The Bloker B sequence end to end: refusal, restart, then the wide seek that used to splice.

        Before the fix the first request was answered from the stored file with no durable record, so
        this same wide seek after the restart was judged onto the view — two byte orders inside one
        playback.  Refusing the first request is what makes the second one the viewer's real start.
        """
        from fastapi import HTTPException
        begin = self.head_len + 4 * CHUNK
        with self._refuse_ledger_writes():
            with self.assertRaises(HTTPException) as caught:
                await self._get(self._window(4, 1))
        self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(self.source.bytes_read, 0,
                         "the refused request had already handed the viewer bytes to splice under")
        playback_view.reset_state()
        self.source.requests.clear()
        status, headers, body, _e, _r = await self._get(self._window(4, 40))
        self.assertEqual(status, 206)
        self.assertEqual(body, self.virtual()[begin:begin + 40 * CHUNK],
                         "the seek after the restart was answered from the stored file")
        self.assertEqual(headers.get("etag"), playback_view.session_etag(
            ref=REF, total=self.total, session_id=SESSION),
            "the bytes went out under a validator that named another order")

    async def test_a_proved_view_still_needs_its_identity_record_to_be_kept(self):
        from fastapi import HTTPException
        self.source.requests.clear()
        with self._refuse_ledger_writes():
            with self.assertRaises(HTTPException) as caught:
                await self._get(self.start_range)
        self.assertEqual(caught.exception.status_code, 502,
                         "a proved view was traded for an unrecorded stored answer")
        self.assertEqual(playback_view.view_stats()["pins"], 0,
                         "the abandoned fall-back left a record for a viewer that got no bytes")


# ------------------------------------------------------------------------------------------- rollback38


class TestTheValidatorGrammar(unittest.TestCase):
    """Which token is a witness, and what it witnesses: a prefix test with no I/O, then the digest."""

    def test_only_a_view_validator_names_view_bytes(self):
        self.assertTrue(playback_view.names_view_validator(FOREIGN))
        self.assertTrue(playback_view.names_view_validator("v38-0123456789abcdef"))
        self.assertFalse(playback_view.names_view_validator('"stale"'))
        self.assertFalse(playback_view.names_view_validator('"1767139200-4096"'))
        self.assertFalse(playback_view.names_view_validator(None))
        self.assertFalse(playback_view.names_view_validator("   "))
        self.assertFalse(playback_view.names_view_validator("*"))

    def test_the_digest_is_what_the_validator_promises(self):
        self.assertEqual(playback_view._validator_digest(FOREIGN), "0123456789abcdef")
        self.assertEqual(playback_view._validator_digest(" v38-0123456789abcdef "), "0123456789abcdef")
        self.assertIsNone(playback_view._validator_digest('"v38-'))
        self.assertIsNone(playback_view._validator_digest(None))
        self.assertIsNone(playback_view._validator_digest('"stale"'))


class TestARollbackKeepsTheWitnessItWrote(_Fix):
    """rollback38: the switch going off invalidates the promise, not the bytes a player is holding.

    A viewer that was served a view keeps its validator, and a 206 of stored bytes answering it splices
    two orders into one file.  That is the one case the ledger can still prove, so it is the one case the
    range policy reaches outside the flag for.  A token the ledger does not know is not evidence, and
    keeps the shipped 206 (B1).
    """

    async def test_a_validator_the_ledger_still_names_is_not_answered_with_stored_bytes(self):
        etag = await self._bound_view()
        self.assertEqual(playback_view._REGISTRY.session_digest(session_id=SESSION, ref=REF,
                                                   total=self.total),
                         playback_view._validator_digest(etag))
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            self.assertIsNone(playback_view.session_etag(ref=REF, total=self.total,
                                                         session_id=SESSION),
                              "the off switch still advertises a view validator")
            self.assertTrue(playback_view.confirms_view_validator(
                ref=REF, total=self.total, session_id=SESSION, validator=etag))
            status, headers, body, _e, _r = await self._get(self._window(4, 1), if_range=etag)
        self.assertEqual(status, 200,
                         "a rollback answered its own view validator with a partial of other bytes")
        self.assertIsNone(headers.get("content-range"), "the fallback still claimed a range")
        self.assertEqual(body, self.file["bytes"],
                         "the whole representation was not the stored file")

    async def test_a_validator_nobody_bound_keeps_the_shipped_206(self):
        await self._bound_view()
        begin = self.head_len + 4 * CHUNK
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            self.assertFalse(playback_view.confirms_view_validator(
                ref=REF, total=self.total, session_id=SESSION, validator=FOREIGN))
            status, headers, body, _e, _r = await self._get(self._window(4, 1), if_range=FOREIGN)
        self.assertEqual(status, 206, "a stranger token was promoted to a whole-file transfer")
        self.assertEqual(headers.get("content-range"),
                         f"bytes {begin}-{begin + CHUNK - 1}/{self.total}")
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK])

    async def test_a_read_that_cannot_name_its_session_is_not_guessed_at(self):
        # No session means no scope to ask, so the request stays exactly as 0.8.37 answered it.  The
        # residue is recorded in the canary README: a seek that lost its session header while holding
        # view bytes cannot be recognised from the header alone.
        etag = await self._bound_view()
        begin = self.head_len + 4 * CHUNK
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            # The validator this session really was handed, so the stored answer below cannot be the
            # one an unrecognised token earns: the ledger does vouch for it, and only the missing
            # session -- the half that names which viewer to look it up for -- makes it unusable.
            self.assertTrue(playback_view.confirms_view_validator(
                ref=REF, total=self.total, session_id=SESSION, validator=etag),
                "the token is live, which is what makes the anonymous read the interesting case")
            _s, headers, body, _e, _r = await self._get(self._window(4, 1), session_id=None,
                                                         if_range=etag)
        self.assertEqual(headers.get("content-range"), f"bytes {begin}-{begin + CHUNK - 1}/{self.total}")
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK])

    async def test_an_unreadable_ledger_vouches_for_nothing(self):
        """A ledger that cannot be read answers "no view bytes" even to the token it issued.

        That is the accepted trade (B1: an unaccountable token must not tax an ordinary seek with a
        whole-file transfer), and it is also why the rollback runbook says the file is never deleted:
        the answer for a viewer that *does* hold ``"v38-…"`` bytes is then a stored 206 spliced into a
        playback that started as a view.  So this case is written to read the corrupt file at all --
        restart-shaped, cache cold -- and it is written against the session's own validator, because
        a foreign token would pass the assertion for a reason that has nothing to do with the ledger.
        """
        etag = await self._bound_view()
        begin = self.head_len + 4 * CHUNK
        playback_view.reset_state()           # a process that has to answer from disk, as on rollback
        self._corrupt_ledger()
        reads = []
        real = playback_view.binding_store.load_scope_records

        def counted(scope, **kw):
            reads.append(scope)
            return real(scope, **kw)

        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}), \
                patch.object(playback_view.binding_store, "load_scope_records", counted):
            self.assertFalse(playback_view.confirms_view_validator(
                ref=REF, total=self.total, session_id=SESSION, validator=etag),
                "the token this session was actually given is not vouched for by a broken ledger")
            self.assertFalse(playback_view.confirms_view_validator(
                ref=REF, total=self.total, session_id=SESSION, validator=FOREIGN))
            self.assertTrue(reads, "the corrupt file was on the path, not a warm five-second cache")
            status, _h, body, _e, _r = await self._get(self._window(4, 1), if_range=etag)
        self.assertEqual(status, 206, "a broken ledger was read as proof that view bytes were held")
        self.assertEqual(body, self.file["bytes"][begin:begin + CHUNK],
                         "and the answer is stored bytes: the documented splice risk of deleting it")


if __name__ == "__main__":
    unittest.main()
