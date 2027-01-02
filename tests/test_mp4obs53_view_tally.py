"""mp4obs53: the aggregate MP4 view counters — what qualified, and why the rest stayed stored.

Only the tally is under test here, not the byte order.  What an operator needs from a measurement
window is a bounded name-and-count block on the periodic ``transfer_metrics`` line: with the switch
off nothing at all is booked and the block says so (``null``, an absent measurement) instead of
showing zeros that would read as "no viewer qualified".  No identifiers, no URLs, no per-request rows.

Nothing here needs Telegram, PostgreSQL, the network or a media file.  The source is an in-memory
slice reader, and the layout module is only consulted where a real fallback path is being walked.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import shutil
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from common import transfer_priority
from resolver import playback_view
from resolver.transfer_metrics import (
    TransferMetrics,
    format_period_log_line,
    get_transfer_metrics,
)

SESSION = "7f3a9c1e-2b48-4d0a-9e61-0000obs53"
REF = "telegram:-1002003004005:7777:fictional-only"
FILE_KEY = "tg:chan:1:doc:57524"
TOTAL = 4 * 1024 * 1024
#: A window this module may decide on; below ``SMALL_PROBE_BYTES`` is a probe.
BIG_WINDOW = 1024 * 1024
PROBE_WINDOW = 64 * 1024


def _boom(*_args, **_kwargs):
    """A read that must never happen: the switch is off, so this module looks at nothing."""
    raise AssertionError("the view mechanism must not be reached with the switch off")


@contextmanager
def viewer(session_id=SESSION, role="playback"):
    """The context one viewer's own Range read carries."""
    with transfer_priority.transfer_role(role), \
            transfer_priority.playback_session_id_context(session_id):
        yield


class _TallyBase(unittest.TestCase):
    """The switch, an empty registry and an empty tally for every case."""

    def setUp(self) -> None:
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        self.ledger = tempfile.mkdtemp(prefix="mp4obs53-tally-")
        self.addCleanup(shutil.rmtree, self.ledger, True)
        metrics = get_transfer_metrics()
        metrics.reset()
        self.addCleanup(metrics.reset)

    def switch(self, *, on: bool) -> None:
        """Place ``MP4_VIEW_ENABLED`` for this test only, leaving every other variable alone."""
        env = dict(os.environ)
        env[playback_view.binding_store.FLAG_BINDING_PATH] = os.path.join(
            self.ledger, "bindings.json")
        if on:
            env[playback_view.FLAG_ENABLED] = "true"
        else:
            env.pop(playback_view.FLAG_ENABLED, None)
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def block() -> dict:
        """The tally block as published, or ``None`` while nothing has been measured."""
        return get_transfer_metrics().mp4_view_record()

    @staticmethod
    def counts() -> tuple[dict, dict]:
        record = get_transfer_metrics().mp4_view_record()
        if record is None:
            return {}, {}
        return record.get("qualify", {}), record.get("raw", {})



class ViewQualificationTally(_TallyBase):
    def choice(self, *, total=TOTAL, offset=0, length=BIG_WINDOW, blocks=True,
               ref=REF, file_key=FILE_KEY) -> str:
        with viewer():
            return playback_view.transport_choice(
                ref=ref, file_key=file_key, total=total, offset=offset, length=length,
                blocks=blocks)

    def test_switch_off_reads_nothing_and_books_nothing(self):
        # The gate short-circuits before the context: no session read, no registry, no counter.
        # A booked zero here would be read as "no viewer ever qualified".
        self.switch(on=False)
        with patch.object(playback_view, "_context", _boom):
            with viewer():
                self.assertEqual(
                    playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                                   offset=0, length=BIG_WINDOW),
                    playback_view.TRANSPORT_OFF)
                self.assertIsNone(asyncio.run(playback_view.select_view(
                    ref=REF, file_key=FILE_KEY, total=TOTAL, offset=0, length=BIG_WINDOW,
                    fetch=_boom, manager=_boom)))
        self.assertIsNone(self.block())
        stats = playback_view.view_stats()
        self.assertEqual(stats["file_views"], 0)
        self.assertEqual(stats["pins"], 0)

    def test_non_playback_role_is_its_own_class(self):
        self.switch(on=True)
        with transfer_priority.transfer_role("background"), \
                transfer_priority.playback_session_id_context(SESSION):
            self.assertEqual(
                playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                              offset=0, length=BIG_WINDOW),
                playback_view.TRANSPORT_OFF)
        qualify, _raw = self.counts()
        self.assertEqual(qualify, {"role": 1})

    def test_read_without_a_session_id_is_counted_and_remembered_nothing(self):
        self.switch(on=True)
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(None):
            self.assertEqual(
                playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                              offset=0, length=BIG_WINDOW),
                playback_view.TRANSPORT_OFF)
        qualify, _raw = self.counts()
        self.assertEqual(qualify, {"no-session": 1})
        self.assertEqual(playback_view.view_stats()["pins"], 0)

    def test_unstated_length_and_unidentifiable_read_are_separate_classes(self):
        self.switch(on=True)
        self.choice(total=0)
        self.choice(total=None)
        self.choice(ref="")
        self.choice(file_key="")
        self.choice(offset=-1)
        qualify, _raw = self.counts()
        self.assertEqual(qualify, {"no-total": 2, "no-file-id": 3})

    def test_probe_and_qualifying_reads_are_told_apart(self):
        self.switch(on=True)
        self.choice(length=PROBE_WINDOW)
        self.choice(length=BIG_WINDOW, file_key="tg:chan:1:doc:57525")
        qualify, raw = self.counts()
        self.assertEqual(qualify, {"probe": 1, "qualifies": 1})
        # The probe was answered from the stored file, which is a fallback with its own reason.
        self.assertEqual(raw, {"probe": 1})

    def test_one_read_books_exactly_one_qualification(self):
        self.switch(on=True)
        self.assertEqual(self.choice(), playback_view.TRANSPORT_VIEW)
        qualify, _raw = self.counts()
        self.assertEqual(qualify, {"qualifies": 1})

    def test_a_tally_that_breaks_cannot_change_the_answer(self):
        self.switch(on=True)
        with patch.object(TransferMetrics, "note_mp4_view", _boom), \
                patch.object(TransferMetrics, "note_mp4_view_raw", _boom):
            self.assertEqual(self.choice(), playback_view.TRANSPORT_VIEW)
            self.assertEqual(self.choice(length=PROBE_WINDOW), playback_view.TRANSPORT_IDENTITY)
        self.assertIsNone(self.block())


class ViewFallbackTally(_TallyBase):
    def setUp(self) -> None:
        super().setUp()
        self.switch(on=True)

    def test_pinned_session_books_its_reason_once_per_read(self):
        key = playback_view._pin_key(SESSION, ref=REF, file_key=FILE_KEY, total=TOTAL)
        playback_view._REGISTRY.pin(key, playback_view._IDENTITY)
        with viewer():
            self.assertEqual(
                playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                              offset=0, length=BIG_WINDOW),
                playback_view.TRANSPORT_IDENTITY)
        _qualify, raw = self.counts()
        self.assertEqual(raw, {"pinned-identity": 1})

    def test_caller_without_block_machinery_is_not_blamed_on_the_file(self):
        with viewer():
            self.assertEqual(
                playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                              offset=0, length=BIG_WINDOW, blocks=False),
                playback_view.TRANSPORT_IDENTITY)
        _qualify, raw = self.counts()
        self.assertEqual(raw, {"no-blocks": 1})

    def test_a_published_verdict_is_booked_under_its_own_reason(self):
        file_id = playback_view.file_identity(ref=REF, file_key=FILE_KEY, total=TOTAL)
        view, claimed = playback_view._REGISTRY.claim(file_id, SESSION)
        self.assertTrue(claimed)
        playback_view._REGISTRY.publish(file_id, view, state="none", reason="layout-none")
        with viewer():
            self.assertEqual(
                playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                              offset=0, length=BIG_WINDOW),
                playback_view.TRANSPORT_IDENTITY)
        _qualify, raw = self.counts()
        self.assertEqual(raw, {"layout-none": 1})

    def test_a_verdict_without_a_reason_is_not_an_empty_key(self):
        file_id = playback_view.file_identity(ref=REF, file_key=FILE_KEY, total=TOTAL)
        view, _claimed = playback_view._REGISTRY.claim(file_id, SESSION)
        playback_view._REGISTRY.publish(file_id, view, state="none")
        with viewer():
            playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                           offset=0, length=BIG_WINDOW)
        _qualify, raw = self.counts()
        self.assertEqual(raw, {"declined": 1})

    def test_free_text_never_becomes_a_log_key(self):
        # ``playback_view_tail`` quotes byte counts in its own abort messages; only the allowlisted
        # names may reach a record, so anything else collapses to ``other``.
        playback_view._book_raw("window at 1024 yielded 5 of 10 B")
        playback_view._book_raw("tail-refused")
        _qualify, raw = self.counts()
        self.assertEqual(raw, {"other": 1, "tail-refused": 1})
        self.assertNotIn("window at 1024 yielded 5 of 10 B",
                         get_transfer_metrics().mp4_view_record()["raw"])

    def test_a_fail_closed_read_books_no_fallback(self):
        # A durable binding that cannot be reproduced raises instead of serving stored bytes.
        playback_view._book_raw("pin-refused", fail_closed=True)
        self.assertIsNone(self.block())


class ViewParallelTally(_TallyBase):
    def test_concurrent_reads_lose_no_count(self):
        self.switch(on=True)
        readers, per_reader = 8, 25

        def read(index: int) -> None:
            # Each worker thread carries its own viewer context, as a request does.
            with transfer_priority.transfer_role("playback"), \
                    transfer_priority.playback_session_id_context(f"session-{index}"):
                for item in range(per_reader):
                    playback_view.transport_choice(
                        ref=REF, file_key=f"tg:chan:1:doc:{index}:{item}", total=TOTAL,
                        offset=0, length=BIG_WINDOW)

        with concurrent.futures.ThreadPoolExecutor(max_workers=readers) as pool:
            list(pool.map(read, range(readers)))
        qualify, _raw = self.counts()
        self.assertEqual(qualify, {"qualifies": readers * per_reader})


class ViewDecisionTally(unittest.IsolatedAsyncioTestCase):
    """The reasons the decision path books, walked on the real ``select_view`` entry point."""

    def setUp(self) -> None:
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        metrics = get_transfer_metrics()
        metrics.reset()
        self.addCleanup(metrics.reset)
        # A pinned session writes a durable binding, and the production default path belongs to the
        # resolver's container: the case names its own, exactly as the binding tests do.
        ledger = tempfile.mkdtemp(prefix="mp4obs53-decide-")
        self.addCleanup(shutil.rmtree, ledger, True)
        env = {**os.environ,
               playback_view.FLAG_ENABLED: "true",
               playback_view.binding_store.FLAG_BINDING_PATH: os.path.join(ledger, "bindings.json")}
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Which layout module imports is not what these cases are about, and a missing one short-circuits
        # the head read: every case states the builder it wants, so no reason depends on the environment.
        builder = patch.object(playback_view, "_builder_state",
                               {"tried": True, "builder": lambda *_args: None})
        builder.start()
        self.addCleanup(builder.stop)

    @staticmethod
    async def _failing_source(offset: int, length: int) -> bytes:
        raise TimeoutError("the source stopped answering")

    @staticmethod
    async def _cancelled_source(offset: int, length: int) -> bytes:
        raise asyncio.CancelledError

    class _Manager:
        block_size = 256 * 1024

        async def stream(self, key, offset, length, total, fetch, **kwargs):
            yield await fetch(offset, length)

    async def _select(self, fetch) -> object:
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(SESSION):
            return await playback_view.select_view(
                ref=REF, file_key=FILE_KEY, total=TOTAL, offset=0, length=BIG_WINDOW,
                fetch=fetch, manager=self._Manager())

    def _counts(self) -> tuple[dict, dict]:
        record = get_transfer_metrics().mp4_view_record()
        if record is None:
            return {}, {}
        return record.get("qualify", {}), record.get("raw", {})

    async def test_interrupted_source_falls_back_and_says_so(self):
        self.assertIsNone(await self._select(self._failing_source))
        qualify, raw = self._counts()
        # ``select_view`` is reached after ``transport_choice`` booked the window class for the request,
        # so booking it here too would count one read twice; only the fallback reason appears.
        self.assertEqual(qualify, {})
        self.assertEqual(raw, {"select-exception": 1})
        # The viewer is now bound to the stored file, so its next read cannot switch representation.
        self.assertEqual(playback_view.view_stats()["pins"], 1)

    async def test_a_cancelled_read_books_no_fallback_and_frees_the_claim(self):
        with self.assertRaises(asyncio.CancelledError):
            await self._select(self._cancelled_source)
        _qualify, raw = self._counts()
        # p0view60: giving up mid-read still took a qualified read off the player, so it is booked as
        # an unserved view rather than vanishing from the tally.  What must stay unbooked is a
        # *fallback* reason: nothing fell back to the stored file here, the reader went away.
        self.assertEqual(raw, {"cancelled": 1})
        # A reader giving up says nothing about the file, so the claim goes back rather than being
        # published as a verdict: the entry stays undecided for a later read, unblessed and undeclined.
        stats = playback_view.view_stats()
        self.assertEqual(stats["states"], {"pending": 1})
        self.assertEqual(stats["pins"], 1)

    async def test_build_slots_full_is_booked_as_build_busy(self):
        # MAX_BUILDS is a ceiling on the decision, not on the file: the claim goes back and the
        # reason has to survive to the tally, or the GO criterion nobody can measure stays invisible.
        async def ready_head(*_args, **_kwargs):
            return ("ready", 0)

        async def busy(builder, prefix, total, ref):
            return None, playback_view.BUILD_BUSY

        with patch.object(playback_view, "_head_prefix", ready_head), \
                patch.object(playback_view, "_ask_builder", busy):
            self.assertIsNone(await self._select(_boom))
        _qualify, raw = self._counts()
        self.assertEqual(raw, {"build-busy": 1})

    async def test_a_layout_module_that_is_missing_names_itself(self):
        with patch.object(playback_view, "_builder_state", {"tried": True, "builder": None}):
            self.assertIsNone(await self._select(_boom))
        _qualify, raw = self._counts()
        self.assertEqual(raw, {"no-layout-module": 1})


class ViewMetricsRecord(unittest.TestCase):
    def setUp(self) -> None:
        self.metrics = TransferMetrics()
        # The gauges come from the real registry, so the case states the registry it expects rather
        # than inheriting whatever an earlier module left pinned.
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        get_transfer_metrics().reset()
        self.addCleanup(get_transfer_metrics().reset)

    def test_absent_is_not_zero(self):
        self.assertIsNone(self.metrics.mp4_view_record())
        self.assertIsNone(self.metrics.snapshot()["mp4_view"])
        self.assertIsNone(self.metrics.period_log_record()["mp4_view"])

    def test_only_observed_names_are_published(self):
        self.metrics.note_mp4_view("qualifies")
        self.metrics.note_mp4_view("qualifies")
        self.metrics.note_mp4_view_raw("build-busy")
        record = self.metrics.mp4_view_record()
        self.assertEqual(record["qualify"], {"qualifies": 2})
        self.assertEqual(record["raw"], {"build-busy": 1})
        # A name that never occurred is absent, not carried as a zero.
        self.assertNotIn("no-session", record["qualify"])
        self.assertNotIn("registry-full", record["raw"])
        # The periodic record carries the same block and stays valid JSON.
        line = json.loads(format_period_log_line(self.metrics.period_log_record()))
        self.assertEqual(line["mp4_view"]["qualify"], record["qualify"])
        self.assertEqual(line["mp4_view"]["raw"], record["raw"])

    def test_unlisted_and_unusable_names_cannot_widen_the_record(self):
        for value in ("never-listed-name", "session-42", None, 7, ["a"], {"k": "v"}):
            self.metrics.note_mp4_view(value)
            self.metrics.note_mp4_view_raw(value)
        self.metrics.note_mp4_view_raw("")
        self.assertIsNone(self.metrics.mp4_view_record())

    def test_reset_returns_the_record_to_unmeasured(self):
        self.metrics.note_mp4_view("probe")
        self.assertIsNotNone(self.metrics.mp4_view_record())
        self.metrics.reset()
        self.assertIsNone(self.metrics.mp4_view_record())

    def test_registry_gauges_follow_the_switch(self):
        # Retained bytes and pin counts qualify a window against the 96 MiB ceiling, but with the
        # switch off the registry is empty by construction: publishing it would be a false zero.
        metrics = get_transfer_metrics()
        metrics.note_mp4_view("qualifies")
        env = dict(os.environ)
        env.pop("MP4_VIEW_ENABLED", None)
        with patch.dict(os.environ, env, clear=True):
            self.assertNotIn("registry", metrics.mp4_view_record())
        with patch.dict(os.environ, {**env, "MP4_VIEW_ENABLED": "true"}, clear=True):
            record = metrics.mp4_view_record()
        self.assertEqual(record["registry"]["file_views"], 0)
        self.assertIn("retained_bytes", record["registry"])


if __name__ == "__main__":
    unittest.main()
