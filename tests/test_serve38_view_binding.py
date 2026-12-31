"""serve38: which playback session gets which MP4 byte order, and what that costs the source.

The transport question is not "can we reorder bytes" (layout38 answers that) but whether a real
resolver request can be served from the reordered representation without ever mixing the two, without
fetching a sample nobody asked for, and without touching a file that does not qualify.  These tests
hold the layout contract double in place of ``resolver/mp4_layout.py`` and drive the seam the provider
uses, on a synthetic file of a few hundred KiB: no Telegram, no network, no media, no PostgreSQL.

Everything is generated here — RFC 5737 documentation addresses are not needed because nothing reaches
HTTP in this file, and the identifiers are fictional.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))

import serve38_layout_double as layout_double
from common import transfer_priority
from resolver import playback_view
from resolver.telegram_stream import ParallelTelegramStreamManager

CHUNK = layout_double.CHUNK
BLOCK = 4 * CHUNK
SESSION = "7f3a9c1e-2b48-4d0a-9e61-0000serve3"
OTHER = "7f3a9c1e-2b48-4d0a-9e61-1111serve3"
REF = "telegram:-1002003004005:7777:fictional-only"
FILE_KEY = "tg:chan:1:doc:57524"


def _load_double():
    spec = importlib.util.spec_from_file_location(
        "serve38_layout_double",
        Path(__file__).parent / "fixtures" / "serve38_layout_double.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _publish(module) -> None:
    """Stand in for layout38's module at the exact import path production uses."""
    fake = types.ModuleType("resolver.mp4_layout")
    fake.build_layout = module.build_layout
    sys.modules["resolver.mp4_layout"] = fake


class _Fetch:
    """The source: serves slices of a synthetic file and remembers every read it was asked for."""

    def __init__(self, data: bytes, *, fail_at=None):
        self.data = data
        self.requests: list[tuple[int, int]] = []
        self.fail_at = set(fail_at or ())

    async def __call__(self, offset: int, length: int) -> bytes:
        self.requests.append((int(offset), int(length)))
        if any(offset + length > start for start in self.fail_at):
            raise TimeoutError("synthetic source failure")
        return self.data[offset:offset + length]

    @property
    def offsets(self) -> list[int]:
        return [off for off, _ in self.requests]

    def touched(self, runs: dict, name: str) -> int:
        start, size = runs[name]
        return sum(1 for off, length in self.requests if start <= off < start + size)


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        self.binding_dir = tempfile.mkdtemp(prefix="mp4-view-bindings-")
        self.addCleanup(shutil.rmtree, self.binding_dir, ignore_errors=True)
        self.module = _load_double()
        # pad=BLOCK puts a free box ahead of moov, so the head spans two source blocks: a decision
        # then genuinely takes time and a reader has something to wait for.
        self.file = self.module.build_file(video=8, middle=40, audio=8, pad=BLOCK)
        self.total = len(self.file["bytes"])
        self.fetch = _Fetch(self.file["bytes"])
        self.mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=4, block_size=BLOCK, read_ahead_bytes=3 * BLOCK,
            max_cache_bytes=8 * 1024 * 1024, cache_ttl_seconds=120.0,
            download_timeout_seconds=30.0, timeout_retries=0, error_retries=0)
        self.addCleanup(self.mgr.close)
        self.env = patch.dict(os.environ, {
            playback_view.FLAG_ENABLED: "true",
            playback_view.FLAG_DECIDE_WAIT: "5",
            playback_view.binding_store.FLAG_BINDING_PATH:
                os.path.join(self.binding_dir, "bindings.json"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def publish_double(self) -> None:
        _publish(self.module)
        self.addCleanup(sys.modules.pop, "resolver.mp4_layout", None)
        self.addCleanup(playback_view.reset_state)

    def hide_layout(self) -> None:
        """A build without layout38, told the way an absent module actually looks to the importer."""
        patcher = patch.dict(sys.modules, {"resolver.mp4_layout": None})
        patcher.start()
        self.addCleanup(patcher.stop)

    async def read(self, offset: int, length, *, session_id: str = SESSION,
                   choice_only: bool = False):
        """One provider read, taken the way ``_range_stream`` takes it."""
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(session_id):
            choice = playback_view.transport_choice(
                ref=REF, file_key=FILE_KEY, total=self.total, offset=offset, length=length)
            if choice_only or choice != playback_view.TRANSPORT_VIEW:
                return choice, None
            stream = await playback_view.select_view(
                ref=REF, file_key=FILE_KEY, total=self.total, offset=offset, length=length,
                fetch=self.fetch, manager=self.mgr,
                stream_kwargs={"job_key": "acc1", "account_id": "acc1",
                               "playback_session_id": session_id, "background": False})
            if stream is None:
                return choice, None
            chunks = []
            try:
                async for chunk in stream:
                    chunks.append(chunk)
            finally:
                await stream.aclose()
            return choice, b"".join(chunks)

    async def read_identity(self, offset: int, length) -> bytes:
        """The stored file, window by window, as 0.8.37 served it."""
        stream = self.mgr.stream(FILE_KEY, offset, length, self.total, self.fetch,
                                 job_key="acc1", account_id="acc1",
                                 playback_session_id=SESSION)
        chunks = []
        async for chunk in stream:
            chunks.append(chunk)
        return b"".join(chunks)


class TestBinding(_Base):
    """Who is allowed to be served a view, and what the answer costs a file that is not eligible."""

    async def test_a_disabled_view_changes_nothing_at_all(self):
        self.publish_double()
        with patch.dict(os.environ, {playback_view.FLAG_ENABLED: "false"}):
            choice, served = await self.read(0, self.total)
        self.assertEqual(choice, playback_view.TRANSPORT_OFF)
        self.assertIsNone(served)
        self.assertEqual(self.fetch.requests, [], "a disabled view still touched the source")
        self.assertEqual(playback_view.view_stats(),
                         {"file_views": 0, "pins": 0, "retained_bytes": 0, "states": {}})

    async def test_a_background_read_is_not_a_candidate(self):
        self.publish_double()
        with transfer_priority.transfer_role("background"), \
                transfer_priority.playback_session_id_context(SESSION):
            choice = playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=self.total,
                                                    offset=0, length=self.total)
        self.assertEqual(choice, playback_view.TRANSPORT_OFF)
        self.assertEqual(playback_view.view_stats()["pins"], 0)

    async def test_a_read_that_cannot_name_its_session_is_not_a_decision_candidate(self):
        # ttl38 blocker 1: such a read is not a viewer this module can keep consistent, so it gets no
        # record at all — no claim, no head read, no file judgement, nothing remembered.  A session id is
        # what qualifies a reader for the view representation, on both seams and not just the cheap one.
        self.publish_double()
        choice, served = await self.read(0, self.total, session_id=None)
        self.assertEqual(choice, playback_view.TRANSPORT_OFF)
        self.assertIsNone(served, "a reader that names no session was handed a view stream")
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(None):
            self.assertIsNone(await playback_view.select_view(
                ref=REF, file_key=FILE_KEY, total=self.total, offset=0, length=self.total,
                fetch=self.fetch, manager=self.mgr,
                stream_kwargs={"job_key": "acc1", "account_id": "acc1",
                               "playback_session_id": None, "background": False}))
        self.assertEqual(self.fetch.requests, [], "an unattributed read touched the source")
        self.assertEqual(playback_view.view_stats(),
                         {"file_views": 0, "pins": 0, "retained_bytes": 0, "states": {}})

    async def test_an_unknown_length_is_not_a_candidate(self):
        self.publish_double()
        choice, _served = await self.read(0, self.total)
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(SESSION):
            self.assertEqual(playback_view.transport_choice(
                ref=REF, file_key=FILE_KEY, total=None, offset=0, length=self.total),
                playback_view.TRANSPORT_OFF)

    async def test_a_probe_is_answered_from_the_stored_file_and_stays_there(self):
        self.publish_double()
        choice, served = await self.read(0, 8192)
        self.assertEqual(choice, playback_view.TRANSPORT_IDENTITY)
        self.assertIsNone(served)
        self.assertEqual(self.fetch.requests, [], "a probe was given the expensive path")
        choice2, served2 = await self.read(0, self.total)
        self.assertEqual(choice2, playback_view.TRANSPORT_IDENTITY)
        self.assertIsNone(served2)
        self.assertEqual(playback_view.view_stats()["file_views"], 0,
                         "a bound session still let somebody rewrite the file under it")

    async def test_a_deep_seek_before_any_decision_comes_from_the_stored_file(self):
        self.publish_double()
        choice, served = await self.read(self.total - CHUNK, CHUNK)
        self.assertEqual(choice, playback_view.TRANSPORT_IDENTITY)
        self.assertIsNone(served)

    async def test_nothing_is_decided_when_the_layout_module_is_absent(self):
        self.hide_layout()
        # The builder import is cached per process, and a sibling suite pops the same sys.modules key,
        # so the absence has to be re-observed here rather than trusted from the previous test's cleanup.
        playback_view.reset_state()
        choice, served = await self.read(0, self.total)
        self.assertEqual(choice, playback_view.TRANSPORT_VIEW)
        self.assertIsNone(served, "a view was served without a layout module to build one")
        self.assertEqual(self.fetch.requests, [], "bytes moved for a file nobody can rewrite")
        self.assertEqual(playback_view.view_stats()["states"], {"none": 1})

    async def test_an_ordinary_head_is_judged_once_and_never_tried_again(self):
        self.publish_double()
        head = self.file["bytes"][:self.file["payload_start"]].replace(b"moov", b"mdat", 1)
        self.assertIn(b"mdat", head)  # mdat before moov: the non-faststart case
        data = head + self.file["bytes"][self.file["payload_start"]:]
        self.file["bytes"] = data
        self.fetch.data = data
        served = (await self.read(0, self.total))[1]
        self.assertIsNone(served)
        self.assertEqual(playback_view.view_stats()["states"], {"none": 1})
        reads = len(self.fetch.requests)
        _choice, again = await self.read(0, self.total)
        self.assertIsNone(again)
        self.assertEqual(len(self.fetch.requests), reads,
                         "a decided file was parsed a second time")
        _choice, third = await self.read(0, self.total, session_id=OTHER)
        self.assertIsNone(third)
        self.assertEqual(len(self.fetch.requests), reads,
                         "an ordinary movie was re-probed for the next viewer")

    async def test_a_source_failure_is_not_recorded_as_a_verdict(self):
        self.publish_double()
        self.fetch.fail_at = {BLOCK}
        _choice, served = await self.read(0, self.total)
        self.assertIsNone(served, "a source that stopped answering was served as a view")
        self.assertEqual(playback_view.view_stats()["states"], {"pending": 1},
                         "one failed head read became a permanent judgement about the file")
        self.fetch.fail_at = set()
        _choice2, again = await self.read(0, self.total, session_id=OTHER)
        self.assertIsNotNone(again, "a read that never happened disqualified the file itself")

    async def test_a_session_left_on_stored_bytes_cannot_later_take_the_view(self):
        self.publish_double()
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(SESSION):
            keys = playback_view._binding_keys(ref=REF, file_key=FILE_KEY, total=self.total,
                                               offset=0)
            _session, file_id, _pin, _total = keys
            view, claimed = playback_view._REGISTRY.claim(file_id, OTHER)
            self.assertTrue(claimed)
            self.assertEqual(playback_view.transport_choice(
                ref=REF, file_key=FILE_KEY, total=self.total, offset=0, length=self.total),
                playback_view.TRANSPORT_IDENTITY)
            layout = self.module.build_layout(self.file["bytes"][:self.file["payload_start"]],
                                              self.total)
            playback_view._REGISTRY.publish(file_id, view, state="layout", digest="aabbccddeeff",
                                            layout=layout, header=layout.header, spans=16)
            self.assertEqual(playback_view.transport_choice(
                ref=REF, file_key=FILE_KEY, total=self.total, offset=0, length=self.total),
                playback_view.TRANSPORT_IDENTITY,
                "a session already served stored bytes was handed a view it never agreed to")

    async def test_only_a_bound_session_is_given_a_validator(self):
        await self.publish_and_decide()
        digest = playback_view.bound_digest(ref=REF, file_key=FILE_KEY, total=self.total,
                                          session_id=SESSION)
        self.assertEqual(playback_view.session_etag(ref=REF, total=self.total,
                                                   session_id=SESSION), f'"v38-{digest}"')
        self.assertIsNone(playback_view.session_etag(ref=REF, total=self.total, session_id=None))
        self.assertIsNone(playback_view.session_etag(ref=REF, total=self.total + CHUNK,
                                                    session_id=SESSION),
                          "one validator was allowed to cover two files")

    async def test_the_first_qualified_read_binds_the_session_to_the_view(self):
        layout = await self.publish_and_decide()
        served = self.served
        self.assertEqual(served[:len(layout.header)], layout.header)
        self.assertEqual(len(served), self.total)
        self.assertEqual(playback_view.view_stats()["states"], {"layout": 1})
        self.assertEqual(playback_view.view_stats()["pins"], 1)

    async def test_a_second_connection_of_the_same_session_follows_the_same_decision(self):
        await self.publish_and_decide()
        again, body = await self.read(0, CHUNK, session_id=SESSION)
        self.assertEqual(again, playback_view.TRANSPORT_VIEW)
        self.assertEqual(body, self.served[:CHUNK])

    async def test_a_second_session_of_a_decided_file_gets_the_same_view(self):
        await self.publish_and_decide()
        before = len(self.fetch.requests)
        choice, body = await self.read(0, self.total, session_id=OTHER)
        self.assertEqual(choice, playback_view.TRANSPORT_VIEW)
        self.assertEqual(body, self.served)
        self.assertLessEqual(len(self.fetch.requests) - before, 4,
                             "the second session re-parsed the head instead of reusing the verdict")

    async def test_a_pending_decision_never_blocks_a_reader_that_is_not_its_owner(self):
        self.publish_double()
        gate = asyncio.Event()
        slow = _SlowFetch(self.file["bytes"], gate)
        self.fetch = slow

        async def deciding():
            return await self.read(0, self.total, session_id=SESSION)

        with patch.object(playback_view, "decide_wait_seconds", return_value=0.05):
            task = asyncio.create_task(deciding())
            await asyncio.sleep(0.05)
            other_choice, other = await self.read(0, self.total, session_id=OTHER)
            gate.set()
            await task
        self.assertEqual(other_choice, playback_view.TRANSPORT_IDENTITY)
        self.assertIsNone(other, "a waiting reader was handed bytes of a view it is not bound to")

    async def test_a_reader_does_not_wait_out_a_decision_that_never_settles(self):
        self.publish_double()
        gate = asyncio.Event()
        self.fetch = _SlowFetch(self.file["bytes"], gate)
        self.addCleanup(gate.set)
        with patch.object(playback_view, "decide_wait_seconds", return_value=0.05):
            task = asyncio.create_task(self.read(0, self.total, session_id=SESSION))
            await asyncio.sleep(0.02)
            started = asyncio.get_running_loop().time()
            own_choice, own = await self.read(0, self.total, session_id=SESSION)
            waited = asyncio.get_running_loop().time() - started
        self.assertEqual(own_choice, playback_view.TRANSPORT_VIEW)
        self.assertIsNone(own, "the reader was handed stored bytes while bound to a pending view")
        self.assertLess(waited, 1.0, f"a same-session reader blocked {waited:.2f}s on a decision")
        gate.set()
        await task

    async def test_reordered_bytes_never_land_in_the_source_cache(self):
        await self.publish_and_decide()
        keys = {key for (key, _block) in self.mgr._cache}
        self.assertTrue([key for key in keys if "|v38:" in key],
                        "the view was served without a cache namespace of its own")
        stored = await self.read_identity(0, BLOCK)
        self.assertEqual(stored, self.file["bytes"][:BLOCK],
                         "the reordered representation polluted the stored file it came from")

    async def publish_and_decide(self):
        self.publish_double()
        choice, served = await self.read(0, self.total)
        self.assertEqual(choice, playback_view.TRANSPORT_VIEW)
        self.assertIsNotNone(served, "the qualified read produced no view")
        self.served = served
        return self.module.build_layout(self.file["bytes"][:self.file["payload_start"]],
                                       self.total)


class TestViewServing(_Base):
    """The window is laid out so that the interleaved region is 16 chunks long: 8 video, 8 audio."""
    """What the view actually costs: the bytes a viewer needs, read once, never across the gap."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.publish_double()
        self.layout = self.module.build_layout(self.file["bytes"][:self.file["payload_start"]],
                                              self.total)
        choice, served = await self.read(0, self.total)
        self.assertEqual(choice, playback_view.TRANSPORT_VIEW)
        self.assertIsNotNone(served)
        self.start_reads = list(self.fetch.requests)
        self.served_start = served

    async def test_the_view_serves_the_same_length_and_the_same_packets(self):
        self.assertEqual(len(self.served_start), self.total)
        self.assertEqual(self.served_start[:self.file["head_len"]], self.layout.header)
        self.assertEqual(self.served_start,
                         self.module.virtual_bytes(self.file["bytes"], self.layout))

    async def test_the_head_was_read_once_and_the_table_came_from_memory(self):
        head_reads = [req for req in self.fetch.requests
                      if req[0] < self.file["payload_start"]]
        self.assertEqual([off for off, _ in head_reads], list(range(0, len(head_reads) * BLOCK,
                                                                    BLOCK)),
                         "the head was pulled apart instead of block by block")
        self.assertLessEqual(len(head_reads), 2, f"the head cost {len(head_reads)} source reads")
        self.assertTrue(all(length == BLOCK for _off, length in head_reads))

    async def test_a_deep_seek_stays_inside_the_two_runs_it_needs(self):
        start = self.file["head_len"] + 4 * CHUNK
        before = list(self.fetch.requests)
        _choice, body = await self.read(start, 6 * CHUNK)
        self.assertEqual(len(body), 6 * CHUNK)
        self.assertEqual(body, self.module.virtual_bytes(self.file["bytes"], self.layout)[
            start:start + 6 * CHUNK])
        reads = [req for req in self.fetch.requests[len(before):] if req not in before]
        runs = self.file["runs"]
        crossed = [off for off, _ in reads
                   if runs["middle"][0] <= off < runs["middle"][0] + runs["middle"][1]]
        self.assertEqual(crossed, [], "a seek into the view walked straight across the gap")
        self.assertLessEqual(len(reads), 6, f"a 6-chunk seek cost {len(reads)} provider reads")

    async def test_interleaved_chunks_are_not_one_request_each(self):
        before = len(self.fetch.requests)
        _choice, body = await self.read(self.file["head_len"], 8 * CHUNK)
        self.assertEqual(len(body), 8 * CHUNK)
        reads = len(self.fetch.requests) - before
        self.assertLessEqual(reads, 4,
                             f"8 interleaved chunks cost {reads} provider reads: nothing was joined")

    async def test_bytes_at_the_head_boundary_are_stitched_from_the_header(self):
        head = self.file["head_len"]
        _choice, body = await self.read(head - 100, 200)
        self.assertEqual(len(body), 200)
        self.assertEqual(body[:100], self.layout.header[head - 100:])
        self.assertEqual(body[100:], self.module.virtual_bytes(
            self.file["bytes"], self.layout)[head:head + 100])

    async def test_a_window_that_ends_at_the_file_boundary_is_served_exactly(self):
        tail = 3 * CHUNK
        _choice, body = await self.read(self.total - tail, tail)
        self.assertEqual(len(body), tail)
        self.assertEqual(body, self.module.virtual_bytes(
            self.file["bytes"], self.layout)[-tail:])

    async def test_a_view_read_never_asks_for_bytes_outside_the_file(self):
        for off, length in self.fetch.requests:
            self.assertGreaterEqual(off, 0)
            self.assertLessEqual(off + length, self.total)


class TestPhysicalRuns(_Base):
    """The read planner: join what is near, respect what is far, never invent a byte."""

    def test_near_and_overlapping_extents_become_one_read(self):
        spans = [(0, 1000), (1000, 1000), (2100, 100), (1500, 50)]
        self.assertEqual(playback_view._physical_runs(spans), [(0, 2200)])

    def test_a_far_jump_starts_a_new_read(self):
        far = playback_view._MERGE_GAP + 1
        spans = [(0, 100), (far + 200, 100)]
        self.assertEqual(playback_view._physical_runs(spans), [(0, 100), (far + 200, 100)])

    def test_a_join_never_exceeds_one_read_bound(self):
        spans = [(i * 4096, 4096) for i in range(4000)]
        runs = playback_view._physical_runs(spans)
        self.assertTrue(all(count <= playback_view._MAX_RUN_BYTES for _, count in runs))
        self.assertEqual(sum(count for _, count in runs), 4000 * 4096)


class _SlowFetch(_Fetch):
    """A source that stops answering after the first block until a test releases it."""

    def __init__(self, data: bytes, gate: asyncio.Event):
        super().__init__(data)
        self.gate = gate

    async def __call__(self, offset: int, length: int) -> bytes:
        data = await super().__call__(offset, length)
        if self.requests and len(self.requests) > 1:
            await self.gate.wait()
        return data


class TestHeadPlan(_Base):
    """Only head bytes are judged, and a head that cannot qualify is refused without further reads."""

    def test_a_faststart_head_is_ready_at_the_payload(self):
        status, payload_start = playback_view.head_plan(
            self.file["bytes"][:self.file["payload_start"]], 4 * 1024 * 1024)
        self.assertEqual(status, "ready")
        self.assertEqual(payload_start, self.file["payload_start"])

    def test_padding_boxes_before_moov_are_stepped_over(self):
        head = self.file["bytes"][:self.file["payload_start"]]
        pad = (8 + 100).to_bytes(4, "big") + b"skip" + bytes(100)
        status, payload_start = playback_view.head_plan(pad + head, 4 * 1024 * 1024)
        self.assertEqual(status, "ready")
        self.assertEqual(payload_start, len(pad) + self.file["payload_start"])

    def test_a_moov_we_do_not_have_yet_needs_another_block(self):
        head = self.file["bytes"][:self.file["payload_start"]]
        status, _ = playback_view.head_plan(head[:self.file["payload_start"] - 40], 4 * 1024 * 1024)
        self.assertEqual(status, "more")

    def test_a_non_faststart_file_is_refused_without_reading_further(self):
        late = self.file["bytes"][:self.file["payload_start"]]
        late = late.replace(b"moov", b"mdat", 1) + b"\x00" * 4
        status, _ = playback_view.head_plan(late, 4 * 1024 * 1024)
        self.assertEqual(status, "reject")

    def test_a_fragmented_file_is_refused(self):
        head = self.file["bytes"][:self.file["payload_start"]]
        moof = (8 + 16).to_bytes(4, "big") + b"moof" + bytes(16)
        status, _ = playback_view.head_plan(moof + head, 4 * 1024 * 1024)
        self.assertEqual(status, "reject")

    def test_a_head_bigger_than_the_budget_is_refused(self):
        head = self.file["bytes"][:self.file["payload_start"]]
        pad = (8 + 4096).to_bytes(4, "big") + b"free" + bytes(4096)
        status, _ = playback_view.head_plan(pad + head, 4100)
        self.assertEqual(status, "reject")

    def test_sixty_four_bit_box_sizes_are_honoured(self):
        head = self.file["bytes"][:self.file["payload_start"]]
        wide = ((1).to_bytes(4, "big") + b"free"
                + (16 + 100).to_bytes(8, "big") + bytes(100))
        status, payload_start = playback_view.head_plan(wide + head, 4 * 1024 * 1024)
        self.assertEqual(status, "ready")
        self.assertEqual(payload_start, len(wide) + self.file["payload_start"])

    def test_an_open_ended_mdat_after_moov_ends_the_scan(self):
        head = self.file["bytes"][:self.file["payload_start"]]
        open_ended = head[:self.file["payload_start"] - 8] + (0).to_bytes(4, "big") + b"mdat"
        status, payload_start = playback_view.head_plan(open_ended, 4 * 1024 * 1024)
        self.assertEqual(status, "ready")
        self.assertEqual(payload_start, self.file["payload_start"])

    def test_a_box_that_never_ends_is_refused(self):
        head = self.file["bytes"][:self.file["payload_start"]]
        broken = head[:24] + (0).to_bytes(4, "big") + b"moov" + head[32:]
        status, _ = playback_view.head_plan(broken, 4 * 1024 * 1024)
        self.assertEqual(status, "reject")

    def test_a_truncated_box_header_is_refused_not_hung_on(self):
        head = self.file["bytes"][:self.file["payload_start"]]
        status, _ = playback_view.head_plan(head[:self.file["payload_start"] - 3], 4 * 1024 * 1024)
        self.assertEqual(status, "more")


class _Spanner:
    """A layout that hands back exactly the span list it was given, honest or not."""

    def __init__(self, header: bytes, items: list) -> None:
        self.header = header
        self.items = items

    def iter_spans(self, start, end):
        del start, end
        return iter(self.items)


class TestLayoutProof(_Base):
    """A layout may only be served if it tiles the file exactly; anything else is the stored file."""

    def layout(self):
        return self.module.build_layout(self.file["bytes"][:self.file["payload_start"]], self.total)

    def test_a_honest_layout_survives_and_names_its_runs(self):
        digest, runs = playback_view.validate_layout(self.layout(), self.total,
                                                    self.file["payload_start"])
        self.assertEqual(len(digest), 16)
        self.assertEqual(runs, 16 + 40)

    def test_the_digest_follows_the_header_not_the_call(self):
        first, _runs = playback_view.validate_layout(self.layout(), self.total,
                                                    self.file["payload_start"])
        second, _ = playback_view.validate_layout(self.layout(), self.total,
                                                 self.file["payload_start"])
        self.assertEqual(first, second)
        other = self.module.build_file(video=4, middle=4, audio=4)
        other_layout = self.module.build_layout(other["bytes"][:other["payload_start"]],
                                                len(other["bytes"]))
        self.assertNotEqual(playback_view.validate_layout(
            other_layout, len(other["bytes"]), other["payload_start"])[0], first)

    def test_a_layout_that_leaves_a_hole_is_rejected(self):
        class _Short:
            """Claims a head and covers 100 bytes of a payload that is thousands long."""

            header = bytes(24)

            def iter_spans(self, start, end):
                yield start, 100

        with self.assertRaises(playback_view.LayoutRejected) as ctx:
            playback_view.validate_layout(_Short(), self.total, self.file["payload_start"])
        self.assertIn("tiled", str(ctx.exception))

    def test_a_layout_that_overlaps_itself_is_rejected(self):
        layout = self.layout()
        layout.chunks = [(off, length) for off, length in layout.chunks]
        layout.chunks[3] = (layout.chunks[2][0] + 1, layout.chunks[3][1])
        with self.assertRaises(playback_view.LayoutRejected) as ctx:
            playback_view.validate_layout(layout, self.total, self.file["payload_start"])
        self.assertIn("overlapping", str(ctx.exception))

    def test_a_layout_that_runs_past_the_declared_size_is_rejected(self):
        layout = self.layout()
        layout.chunks[-1] = (self.total - 10, layout.chunks[-1][1])
        with self.assertRaises(playback_view.LayoutRejected):
            playback_view.validate_layout(layout, self.total, self.file["payload_start"])

    def test_a_layout_that_grows_the_head_is_rejected(self):
        layout = self.layout()
        layout.header = layout.header + b"\x00"
        with self.assertRaises(playback_view.LayoutRejected):
            playback_view.validate_layout(layout, self.total, self.file["payload_start"])

    def test_a_layout_that_misreports_its_spans_is_rejected(self):
        head = self.layout().header
        for item in (("x", 10), (0, 0), (0, -5), (True, 4), [0, 1, 2], (0, BLOCK * 40), None, ()):
            with self.assertRaises(playback_view.LayoutRejected):
                playback_view.validate_layout(_Spanner(head, [item]), self.total,
                                              self.file["payload_start"])


class TestAnActiveSessionKeepsItsOrder(_Base):
    """ttl38 blocker 2: a session that keeps reading outlives one binding lifetime, and safely.

    A six-hour binding used to be a hard horizon for anything longer: repeating the same value did not
    extend it, and once it had passed the ledger read as the absence of a binding, so the next seek was
    judged from scratch and could hand the viewer the other representation of the same file.  The
    extension is asked for only when the record is running down (one durable write per half a TTL of
    continued reading), a lapse inside the grace window is survivable, and a ledger that refuses writes
    moves nobody.
    """

    def _key(self) -> tuple:
        return playback_view._pin_key(SESSION, ref=REF, file_key=FILE_KEY, total=self.total)

    def _ids(self) -> tuple:
        store = playback_view.binding_store
        return (store.scope_key(SESSION, REF, self.total),
                store.file_key_hash(REF, FILE_KEY, self.total))

    async def bind_a_view(self) -> str:
        """One qualified read: the file became a view and this session owns that order durably."""
        self.publish_double()
        choice, served = await self.read(0, self.total)
        self.assertEqual(choice, playback_view.TRANSPORT_VIEW)
        self.assertIsNotNone(served, "the qualified read produced no view")
        digest = playback_view.bound_digest(ref=REF, file_key=FILE_KEY, total=self.total,
                                          session_id=SESSION)
        self.assertTrue(digest, "a session bound to a view was left without a digest")
        return digest

    async def test_reading_extends_the_record_only_when_its_lifetime_is_running_down(self):
        digest = await self.bind_a_view()
        store = playback_view.binding_store
        scope, file_hash = self._ids()
        ttl = store.binding_ttl_seconds()
        horizon = store.load_scope_records(scope)[file_hash][1]
        self.assertAlmostEqual(horizon - time.time(), ttl, delta=60)

        # Half its lifetime still to go: an ordinary read of this session buys no durable write.
        with patch("time.time", return_value=horizon - ttl / 2):
            self.assertEqual(playback_view.bound_digest(ref=REF, file_key=FILE_KEY, total=self.total,
                                                       session_id=SESSION), digest)
        # A moment before its horizon the record is still there with its original expiry: an ordinary
        # read of this session bought no durable write.  Reading exactly at the horizon would have hit
        # the strict ``expires_at > now`` filter and reported the record as gone, so the read is one
        # second early and the expiry itself is asserted separately below.
        self.assertEqual(store.load_scope_records(scope, now=horizon - 1)[file_hash][1], horizon,
                         "a renewal was paid for while the record still had half its lifetime left")
        # Separate expiry condition: with no renewal the record still dies on schedule, exactly at its
        # horizon -- the strict filter drops it there, so an unrenewed binding was not silently extended.
        self.assertNotIn(file_hash, store.load_scope_records(scope, now=horizon),
                         "an unrenewed record outlived its own horizon")

        # Running down: the same read extends it, and the session is never moved off its own bytes.
        with patch("time.time", return_value=horizon - ttl / 4):
            self.assertEqual(playback_view.bound_digest(ref=REF, file_key=FILE_KEY, total=self.total,
                                                       session_id=SESSION), digest)
        self.assertGreater(store.load_scope_records(scope, now=horizon)[file_hash][1], horizon,
                           "a session that kept reading fell out of its own binding")

    async def test_a_renewal_is_not_retried_on_every_request(self):
        await self.bind_a_view()
        store = playback_view.binding_store
        scope, file_hash = self._ids()
        moment = store.load_scope_records(scope)[file_hash][1] - store.binding_ttl_seconds() / 4
        with patch("time.time", return_value=moment), \
                patch.object(store, "renew", return_value=None) as renew:
            for _ in range(5):
                self.assertIsNotNone(playback_view._REGISTRY.pinned(self._key()))
        self.assertEqual(renew.call_count, 1,
                         "every Range request of one active session reached the ledger")

    async def test_a_refused_renewal_leaves_the_session_on_the_bytes_it_was_given(self):
        digest = await self.bind_a_view()
        store = playback_view.binding_store
        scope, file_hash = self._ids()
        horizon = store.load_scope_records(scope)[file_hash][1]
        moment = horizon - store.binding_ttl_seconds() / 4
        with patch("time.time", return_value=moment), \
                patch.object(store, "_write_locked",
                             side_effect=store.BindingStoreError("binding ledger write failed")):
            self.assertEqual(playback_view.bound_digest(ref=REF, file_key=FILE_KEY, total=self.total,
                                                       session_id=SESSION), digest,
                             "a ledger that would not take the renewal moved the reader")
        self.assertEqual(store.load_scope_records(scope, now=moment)[file_hash][1], horizon,
                         "a failed renewal corrupted the record it could not extend")

    async def test_a_pause_longer_than_the_binding_still_comes_back_as_the_same_order(self):
        digest = await self.bind_a_view()
        store = playback_view.binding_store
        scope, file_hash = self._ids()
        playback_view.reset_state()                    # a resolver restart into a long pause
        moment = time.time() + store.binding_ttl_seconds() + 60
        with patch("time.time", return_value=moment):
            self.assertEqual(store.load_scope(scope, now=moment), {},
                             "the live view of the ledger stopped distinguishing a lapsed record")
            self.assertEqual(playback_view.bound_digest(ref=REF, file_key=FILE_KEY, total=self.total,
                                                       session_id=SESSION), digest,
                             "a lapsed record was read as the absence of a binding, so the next read of "
                             "this session was free to be judged onto the other representation")
            with transfer_priority.transfer_role("playback"), \
                    transfer_priority.playback_session_id_context(SESSION):
                self.assertEqual(
                    playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=self.total,
                                                   offset=0, length=self.total),
                    playback_view.TRANSPORT_VIEW,
                    "a resumed session whose binding had lapsed was sent down the stored path")
        self.assertGreater(store.load_scope_records(scope, now=moment)[file_hash][1], moment,
                           "the lapse was permanent rather than something the session recovered from")

    async def test_a_record_past_its_grace_period_is_not_resurrected(self):
        await self.bind_a_view()
        store = playback_view.binding_store
        playback_view.reset_state()
        moment = (time.time() + store.binding_ttl_seconds() + store.LAPSE_GRACE_SECONDS + 60)
        with patch("time.time", return_value=moment):
            self.assertIsNone(playback_view._REGISTRY.pinned(self._key()),
                              "a binding nobody has honoured for twice its lifetime came back")
            self.assertIsNone(playback_view.bound_digest(ref=REF, file_key=FILE_KEY, total=self.total,
                                                        session_id=SESSION))
        self.assertFalse(playback_view._REGISTRY._bindings,
                         "an answer of nothing still installed a record")


class TestAReaderThatCannotNameItself(_Base):
    """ttl38 blocker 1: only a viewer that names itself qualifies for the view representation.

    A playback read without a stable ``X-Playback-Session-Id`` cannot be recognised on its next request,
    so any order chosen for it is a promise the proxy keeps only until a restart or an eviction — which
    is the splice the durable ledger exists to prevent.  Such a read is the stored file, permanently, with
    nothing remembered about it: not in RAM, not in the ledger, and not as a validator it could not send
    back.
    """

    def _scope_of(self, session_id) -> str:
        store = playback_view.binding_store
        return store.scope_key(session_id, REF, self.total)

    async def decide_the_file(self) -> None:
        self.publish_double()
        choice, served = await self.read(0, self.total)
        self.assertEqual(choice, playback_view.TRANSPORT_VIEW)
        self.assertIsNotNone(served)

    async def test_a_read_with_no_session_id_qualifies_for_nothing(self):
        await self.decide_the_file()
        ledger = os.path.join(self.binding_dir, "bindings.json")
        before = playback_view.view_stats()
        recorded = json.loads(Path(ledger).read_text())["scopes"]
        self.assertEqual(list(recorded), [self._scope_of(SESSION)],
                         "the durable ledger remembers a reader it cannot attribute")

        choice, served = await self.read(0, self.total, session_id=None)
        self.assertEqual(choice, playback_view.TRANSPORT_OFF,
                         "an unattributed read of a decided file was sent down the view path")
        self.assertIsNone(served)
        self.assertEqual(playback_view.view_stats(), before,
                         "an unattributed read left a record of its own behind")
        self.assertIsNone(playback_view.bound_digest(ref=REF, file_key=FILE_KEY, total=self.total,
                                                    session_id=None),
                          "a validator was derived for a reader with no binding")
        self.assertIsNone(playback_view.session_etag(ref=REF, total=self.total, session_id=None))
        self.assertEqual(json.loads(Path(ledger).read_text())["scopes"], recorded,
                         "an unattributed reader was written into the durable ledger")
        self.assertNotIn(None, [key[0] for key in playback_view._REGISTRY._bindings])
        self.assertNotIn("", [key[0] for key in playback_view._REGISTRY._bindings])

    async def test_a_read_with_no_session_id_stays_stored_after_a_restart(self):
        await self.decide_the_file()
        await self.read(0, self.total, session_id=None)
        playback_view.reset_state()                    # RAM lost, the named session's record survives
        choice, served = await self.read(0, self.total, session_id=None)
        self.assertEqual(choice, playback_view.TRANSPORT_OFF,
                         "after a restart an unattributed read rode a view it was never bound to")
        self.assertIsNone(served)
        named = await self.read(0, self.total)         # the session that can name itself is recovered
        self.assertEqual(named[0], playback_view.TRANSPORT_VIEW)
        self.assertIsNotNone(named[1])

    async def test_the_same_player_returning_with_an_id_is_treated_as_a_new_viewer(self):
        # Nothing was remembered from the anonymous reads, so a client that grows a session id starts
        # clean: it is judged like any other viewer rather than moved onto bytes its own earlier reads
        # were served from a different order.
        await self.read(0, BLOCK, session_id=None)
        self.assertEqual(playback_view.view_stats(),
                         {"file_views": 0, "pins": 0, "retained_bytes": 0, "states": {}})
        await self.decide_the_file()
        self.assertEqual(playback_view.view_stats()["pins"], 1)


if __name__ == "__main__":
    unittest.main()
