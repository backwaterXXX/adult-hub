"""tjoin38: the tail38 adapter as an active caller — what it reads, what it refuses, what it costs.

tail38 proved the *parser* on synthetic bytes.  This file proves the *call site*: that the second
irregular shape is now reached from the selector's own seam, that reaching it stays inside one
block-aligned budget on the real block manager, and that every condition which made the first variant
refuse still makes the whole thing refuse.  The layout modules are the real ones
(:mod:`resolver.mp4_layout`, :mod:`resolver.mp4_layout_tail`), the transport is the real
:class:`ParallelTelegramStreamManager`, and the film is a fictional, sparse, locally generated file of
the reported size — 1.25 GiB that never exists as bytes.

No network, no Telegram, no real media, no PostgreSQL, no user data, no HTTP server.  The geometry, the
offset tables and the presentation order come from ``tests.test_mp4_layout_tail`` (reused, not
re-derived) and the byte rules from ``tests/fixtures/tjoin38_sparse_source.py``.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))

try:  # the block manager imports provider code for retry accounting; nothing here reaches it
    import telethon  # noqa: F401
except ImportError:  # pragma: no cover - depends on the local interpreter
    _stub = MagicMock()
    sys.modules["telethon"] = _stub
    sys.modules["telethon.tl"] = _stub.tl
    sys.modules["telethon.tl.functions"] = _stub.tl.functions
    sys.modules["telethon.tl.types"] = _stub.tl.types
    sys.modules["telethon.errors"] = _stub.errors

import tjoin38_sparse_source as sparse
from common import transfer_priority
from resolver import mp4_layout, mp4_layout_tail
from resolver import playback_view
from resolver import playback_view_tail as tail_view
from resolver.telegram_stream import ParallelTelegramStreamManager
from tests.test_mp4_layout_tail import (box, tables_of, tail_interleaved, tail_key_case,
                                       tail_normal_big_moov, u32)

BUDGET = mp4_layout_tail.BUDGET
BLOCK = sparse.BLOCK
REF = "telegram:-1002003004005:7777:tjoin38fictional"
FILE_KEY = "tg:chan:1:doc:57524"
SESSION = "7f3a9c1e-2b48-4d0a-9e61-tjoin38001"

_key: Optional[Any] = None


def key_case() -> Any:
    """The reported file shape at the reported scale, built once per process."""
    global _key
    if _key is None:
        _key = tail_key_case()
    return _key


def worker_threads() -> int:
    """Threads the bridge could have spawned, ignoring the loop's own bounded default executor."""
    return sum(1 for one in threading.enumerate() if not one.name.startswith("asyncio_"))


def double():
    """serve38's layout contract double, for the faststart half of the correction proof."""
    spec = importlib.util.spec_from_file_location(
        "serve38_layout_double", Path(__file__).parent / "fixtures" / "serve38_layout_double.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Base(unittest.IsolatedAsyncioTestCase):
    """One budget, one block manager, one call — the arguments ``_decide`` passes to the hook."""

    async def asyncSetUp(self) -> None:
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        self.binding_dir = tempfile.mkdtemp(prefix="mp4-view-bindings-")
        self.addCleanup(shutil.rmtree, self.binding_dir, ignore_errors=True)
        tail_view.reset_state()
        self.addCleanup(tail_view.reset_state)
        self.env = patch.dict(os.environ, {
            playback_view.FLAG_ENABLED: "true",
            playback_view.FLAG_PREFIX_BUDGET: str(BUDGET),
            playback_view.binding_store.FLAG_BINDING_PATH:
                os.path.join(self.binding_dir, "bindings.json"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.mgr = ParallelTelegramStreamManager(
            workers=2, global_workers=4, block_size=BLOCK, read_ahead_bytes=BLOCK,
            max_cache_bytes=8 * 1024 * 1024, cache_ttl_seconds=120.0,
            download_timeout_seconds=30.0, timeout_retries=0, error_retries=0)
        self.addCleanup(self.mgr.close)
        self.slots = tail_view._slots._value
        self.threads = worker_threads()

    async def asyncTearDown(self) -> None:
        self.assertEqual(tail_view._slots._value, self.slots, "a decision left its slot behind")
        self.assertEqual(worker_threads(), self.threads, "the bridge kept a thread alive")

    async def decide(self, fixture: Any, *, head: Any = None, budget: int = BUDGET,
                     fetch: Any = None, total: Optional[int] = None,
                     key: str = FILE_KEY) -> tuple[Any, int, str, sparse.SparseSource]:
        src = sparse.SparseSource(fixture)
        held = bytes(src(0, BLOCK)) if head is None else head
        layout, anchor, reason = await tail_view.tail_layout(
            head=held, total=fixture.file_size if total is None else total, budget=budget,
            fetch=src.fetch if fetch is None else fetch, manager=self.mgr, file_key=key,
            stream_kwargs={"job_key": "acc1", "account_id": "acc1",
                           "playback_session_id": SESSION, "background": False},
            ref=REF)
        return layout, anchor, reason, src


# --------------------------------------------------------------------------- the read-free gate


class TestReadFreeGate(_Base):
    """Nothing is fetched for a head that cannot describe an index behind the payload."""

    def heads(self, total: int) -> list[tuple[str, bytes]]:
        ftyp = box(b"ftyp", b"isom" + b"\0" * 4 + b"isomiso2avc1mp41")
        return [
            ("faststart", ftyp + box(b"moov", b"\0" * 64) + box(b"mdat", b"\0" * BLOCK * 4)),
            ("fragmented", ftyp + box(b"styp", b"msdh") + box(b"sidx", b"\0" * 40)),
            ("fragmented-moof", ftyp + box(b"moof", b"\0" * 40) + box(b"mdat", b"\0" * BLOCK * 4)),
            ("metadata-first", ftyp + box(b"meta", b"\0" * 40) + box(b"mdat", b"\0" * BLOCK * 4)),
            ("unknown-box", ftyp + box(b"junk", b"\0" * 40) + box(b"mdat", b"\0" * BLOCK * 4)),
            ("open-ended-mdat", ftyp + (u32(0) + b"mdat") + b"\0" * 64),
            ("mdat-to-eof", ftyp + (u32(total - len(ftyp)) + b"mdat")),
            ("no-ftyp", box(b"free", b"\0" * 16) + (u32(1 << 20) + b"mdat")),
            ("empty-mdat", ftyp + (u32(8) + b"mdat") + box(b"moov", b"\0" * 64)),
            ("index-inside-head", ftyp + (u32(4096) + b"mdat") + b"\0" * 4096
             + box(b"moov", b"\0" * 64)),
            ("truncated-header", ftyp[:5]),
            ("no-head", b""),
            ("broken-length", ftyp + (1).to_bytes(4, "big") + b"mdat"),
        ]

    async def test_no_such_head_reaches_the_source(self):
        fixture = key_case()
        for name, head in self.heads(fixture.file_size):
            with self.subTest(head=name):
                self.assertEqual(tail_view.shape(head, fixture.file_size, BUDGET)[0], "no",
                                 f"{name} was taken for a tail file")
                layout, anchor, reason, src = await self.decide(fixture, head=head)
                self.assertIsNone(layout)
                self.assertEqual(anchor, 0)
                self.assertEqual(reason, tail_view.NO_OPINION,
                                 f"{name} bought a verdict nobody earned")
                self.assertEqual(src.requests, [], f"bytes moved to decide nothing about {name}")

    async def test_a_qualifying_head_names_the_payload_and_nothing_else(self):
        fixture = key_case()
        head = bytes(sparse.SparseSource(fixture)(0, fixture.head_len))
        self.assertEqual(tail_view.shape(head, fixture.file_size, BUDGET),
                         ("tail", fixture.payload))
        self.assertEqual(fixture.payload, 48, "the reported index does not start where we think")
        # A length that cannot be true of this file is not a tail, it is a broken head.
        self.assertEqual(tail_view.shape(head, fixture.head_len + 1, BUDGET), ("no", 0))
        self.assertEqual(tail_view.shape(head[:-1], fixture.file_size, BUDGET), ("no", 0))
        self.assertEqual(tail_view.shape(head, fixture.file_size, fixture.payload), ("no", 0))

    async def test_the_gate_looks_at_headers_it_already_holds(self):
        fixture = key_case()
        held = bytes(sparse.SparseSource(fixture)(0, BLOCK))
        src = sparse.SparseSource(fixture)
        for _ in range(200):
            self.assertEqual(tail_view.shape(held, fixture.file_size, BUDGET), ("tail", 48))
        self.assertEqual(src.requests, [], "the gate read the source")

    async def test_the_head_only_parser_still_cannot_do_this_file(self):
        """The hook is necessary, not a second parser: layout38 refuses the same head."""
        fixture = key_case()
        head = bytes(sparse.SparseSource(fixture)(0, BLOCK))
        self.assertIsNone(mp4_layout.build_layout(head, fixture.file_size))
        self.assertIsNotNone(mp4_layout_tail.build_layout(
            sparse.SparseSource(fixture), fixture.file_size, window=head, budget=BUDGET))


# --------------------------------------------------------------------------- the reported shape


class TestTheKeyCase(_Base):
    """The reported second shape, at the reported scale, reached through the real adapter."""

    async def test_the_index_is_reached_by_the_declared_mdat_size(self):
        fixture = key_case()
        layout, anchor, reason, src = await self.decide(fixture)
        assert layout is not None, reason
        self.assertEqual(reason, "")
        self.assertEqual(anchor, fixture.payload)
        self.assertLessEqual(src.trips, 6, "the decision cost more than a chain walk")
        self.assertLessEqual(src.bytes_read, BUDGET, "the decision read more than its budget")
        for offset, length in src.requests:
            self.assertEqual(offset % BLOCK, 0, "a block read started off a block boundary")
            self.assertTrue(offset >= fixture.mdat_end - BLOCK,
                            f"a read at {offset} went looking inside the payload")
        self.assertEqual(src.payload_trips(), [], "media bytes were fetched to build an index")

    async def test_only_the_necessary_blocks_are_touched(self):
        fixture = key_case()
        layout, anchor, reason, src = await self.decide(fixture)
        assert layout is not None, reason
        metrics = layout.metrics
        self.assertEqual(metrics["view_reads"], len(metrics["reads"]),
                         "the adapter and the transport disagree about the read count")
        self.assertEqual(metrics["view_read_bytes"], sum(n for _o, n in metrics["reads"]))
        self.assertLessEqual(metrics["view_reads"], 4)
        self.assertEqual(metrics["view_block_bytes"], src.bytes_read)
        self.assertLessEqual(metrics["view_block_bytes"], BUDGET,
                             "the block-aligned union escaped the one budget")
        self.assertEqual(metrics["stored"], "tail-moov")
        self.assertEqual(metrics["contract"], mp4_layout_tail.CONTRACT)
        self.assertEqual(metrics["source_cover"], [anchor, fixture.file_size - metrics["shift"]])
        self.assertLess(metrics["index_bytes"], BUDGET)

    async def test_the_bytes_the_transport_already_holds_are_not_requested_again(self):
        """Why the bridge hands the adapter the head block: the same bytes cost the source twice."""
        fixture = key_case()
        layout, anchor, reason, wide = await self.decide(fixture)
        assert layout is not None, reason
        self.assertNotIn(0, [off for off, _ in wide.requests],
                         "the head block the selector already had was fetched a second time")
        self.assertGreaterEqual(layout.metrics["bytes_supplied"], fixture.head_len,
                                "the window that was handed over was not used")
        bare = sparse.SparseSource(fixture)
        calls: list[tuple[int, int]] = []

        def recorded(offset: int, length: int) -> bytes:
            calls.append((int(offset), int(length)))
            return bare(offset, length)

        unwindowed = mp4_layout_tail.build_layout(recorded, fixture.file_size, budget=BUDGET)
        assert unwindowed is not None
        self.assertEqual(unwindowed.metrics["bytes_supplied"], 0)
        self.assertEqual(calls[0][0], 0,
                         "without a window the adapter pays for the head the caller already held")
        self.assertEqual(unwindowed.metrics["index_bytes"], layout.metrics["index_bytes"])

    async def test_the_view_starts_at_the_real_first_media_byte(self):
        fixture = key_case()
        layout, anchor, reason, _src = await self.decide(fixture)
        assert layout is not None, reason
        spans = list(layout.iter_spans(len(layout.header), fixture.file_size))
        self.assertEqual(min(off for off, _ in spans), anchor,
                         "the view reads from where the header lies, not where the media is")
        self.assertEqual(max(off + length for off, length in spans),
                         fixture.file_size - layout.metrics["shift"])
        self.assertEqual(layout.header[:fixture.mdat_start],
                         bytes(sparse.SparseSource(fixture)(0, fixture.mdat_start)))
        self.assertEqual(len(layout.header), anchor + layout.metrics["index_bytes"])

    async def test_a_window_too_small_to_carry_the_index_is_declined_without_media_reads(self):
        fixture = key_case()
        layout, anchor, reason, src = await self.decide(fixture, budget=1 << 20)
        self.assertIsNone(layout)
        self.assertEqual((anchor, reason), (0, "tail-budget"))
        self.assertLessEqual(src.bytes_read, (1 << 20) + BLOCK)
        self.assertEqual(src.payload_trips(), [])

    async def test_the_moved_index_leads_and_still_describes_the_same_length_file(self):
        fixture = key_case()
        layout, anchor, reason, _src = await self.decide(fixture)
        assert layout is not None, reason
        head = layout.header
        stored = sparse.SparseSource(fixture)
        self.assertEqual(head[:fixture.mdat_start], bytes(stored(0, fixture.mdat_start)),
                         "the bytes ahead of the payload moved")
        self.assertEqual(head[fixture.mdat_start:fixture.mdat_start + 8][4:], b"moov",
                         "the index does not lead the virtual file")
        self.assertEqual(head[-4:], b"mdat", "the virtual file does not end in its payload box")
        self.assertEqual(len(head) - 8 + int.from_bytes(head[-8:-4], "big"), fixture.file_size,
                         "the virtual mdat no longer reaches the end of the file")
        self.assertEqual(len(head), anchor + layout.metrics["index_bytes"])

    async def test_the_moved_index_names_every_chunk_and_no_invented_bytes(self):
        fixture = key_case()
        layout, anchor, reason, _src = await self.decide(fixture)
        assert layout is not None, reason
        head = layout.header
        tables = tables_of(head)
        self.assertEqual([len(values) for _a, _w, values in tables], list(fixture.counts()),
                         "the moved index no longer describes every chunk of both tracks")
        for _at, _width, values in tables:
            self.assertEqual(values, sorted(values), "a track's samples were shuffled inside itself")
            self.assertGreaterEqual(min(values), len(head), "the index points back into itself")
            self.assertLess(max(values), fixture.file_size, "the index points past the end")
        spans = sorted(layout.iter_spans(len(head), fixture.file_size))
        starts = {off for off, _n in spans}
        media = set(fixture.offsets("v")) | set(fixture.offsets("a"))
        self.assertLessEqual(starts, media,
                             "the view reads from somewhere that is not a stored chunk boundary")
        self.assertEqual(sum(n for _o, n in spans), fixture.file_size - len(head))

class TestRefusalsStayRefusals(_Base):
    """Every tail refusal is the stored file, with a reason that says which one it was."""

    async def test_an_ordinary_interleaved_film_is_left_original(self):
        fixture = tail_interleaved()
        layout, anchor, reason, src = await self.decide(fixture)
        self.assertIsNone(layout)
        self.assertEqual((anchor, reason), (0, "tail-refused"))
        self.assertLessEqual(src.bytes_read, BUDGET)
        self.assertEqual(src.payload_trips(), [], "payload bytes were read to decide nothing")

    async def test_an_index_over_budget_is_refused_without_being_loaded(self):
        fixture = tail_normal_big_moov()
        self.assertGreater(len(fixture.moov), BUDGET,
                           "the fixture stopped being the large-index case")
        layout, _anchor, reason, src = await self.decide(fixture)
        self.assertIsNone(layout)
        self.assertIn(reason, ("tail-refused", "tail-budget"))
        self.assertLess(max(length for _off, length in src.requests), len(fixture.moov),
                        "the whole offset table was loaded to learn it was too large")
        self.assertLessEqual(src.bytes_read, BUDGET + BLOCK)
        self.assertEqual(src.payload_trips(), [])

    async def test_a_source_fault_is_a_refusal_and_never_a_partial_view(self):
        fixture = key_case()
        broken = sparse.SparseSource(fixture)
        broken.fail_at = {fixture.mdat_end // BLOCK * BLOCK}
        layout, anchor, reason, _src = await self.decide(fixture, fetch=broken.fetch)
        self.assertIsNone(layout)
        self.assertEqual(anchor, 0)
        self.assertIn(reason, ("tail-read", "tail-refused", "tail-timeout"))
        self.assertEqual(len(broken.requests), 1,
                         "a faulting header read was retried instead of ending the decision")

    async def test_a_file_length_that_disagrees_with_the_head_is_refused(self):
        fixture = key_case()
        for total in (fixture.file_size - 1, fixture.file_size + BLOCK):
            with self.subTest(total=total):
                layout, _anchor, reason, src = await self.decide(fixture, total=total)
                self.assertIsNone(layout, "a view was accepted for a file of the wrong length")
                self.assertIn(reason, ("tail-refused", "tail-read"))
                self.assertLessEqual(src.bytes_read, BUDGET + BLOCK)

    async def test_a_missing_adapter_leaves_the_first_variant_alone(self):
        fixture = key_case()
        with patch.object(tail_view, "adapter", lambda: None):
            layout, anchor, reason, src = await self.decide(fixture)
        self.assertEqual((layout, anchor, reason), (None, 0, tail_view.NO_OPINION))
        self.assertEqual(src.requests, [], "a decision without an adapter still read the film")


# --------------------------------------------------------------------------- proof


class TestProofOfWhatCameBack(_Base):
    """A layout is not believed because the adapter returned it; what it promises is checked."""

    async def test_each_lie_about_the_moved_index_is_caught(self):
        fixture = key_case()
        layout, anchor, reason, _src = await self.decide(fixture)
        assert layout is not None, reason
        cases = {
            "header grew": ({"header": layout.header + b"\0"}, "tail-head-drift"),
            "header shrank": ({"header": layout.header[:-1]}, "tail-head-drift"),
            "index length": ({"metrics": {"index_bytes": 1}}, "tail-unverified"),
            "shift": ({"metrics": {"shift": 1}}, "tail-unverified"),
            "contract": ({"metrics": {"contract": "layout38"}}, "tail-unverified"),
            "stored order": ({"metrics": {"stored": "head-moov"}}, "tail-unverified"),
            "refusal marked as accept": ({"metrics": {"accept": False}}, "tail-unverified"),
            "source window": ({"metrics": {"source_cover": [0, 1]}}, "tail-unverified"),
            "source cover shape": ({"metrics": {"source_cover": 48}}, "tail-unverified"),
            "header length metric": ({"metrics": {"header_len": 1}}, "tail-head-drift"),
            "no metrics": ({"metrics": None}, "tail-unverified"),
            "no header": ({"header": None}, "tail-unverified"),
        }
        for name, (mutation, expected) in cases.items():
            with self.subTest(case=name):
                liar = _Liar(layout, fixture, **mutation)
                verdict = tail_view._verify(liar, module=_Module(), total=fixture.file_size,
                                            budget=BUDGET, payload=anchor,
                                            pump=_QuietPump(), ref=REF)
                self.assertEqual(verdict[0], 0, f"{name} was served as a view")
                self.assertEqual(verdict[1], expected)

    async def test_a_payload_position_that_is_not_the_head_is_refused(self):
        fixture = key_case()
        layout, anchor, reason, _src = await self.decide(fixture)
        assert layout is not None, reason
        for payload in (anchor + 8, anchor - 8, 0):
            with self.subTest(payload=payload):
                self.assertEqual(tail_view._verify(layout, module=_Module(),
                                                   total=fixture.file_size, budget=BUDGET,
                                                   payload=payload, pump=_QuietPump(), ref=REF)[1],
                                 "tail-head-drift")

    async def test_the_honest_layout_is_the_one_that_passes(self):
        fixture = key_case()
        layout, anchor, reason, _src = await self.decide(fixture)
        assert layout is not None, reason
        pump = _QuietPump()
        self.assertEqual(tail_view._verify(layout, module=_Module(), total=fixture.file_size,
                                         budget=BUDGET, payload=anchor, pump=pump, ref=REF),
                         (anchor, ""))
        self.assertEqual(layout.metrics["view_reads"], len(pump.reads))
        self.assertEqual(layout.metrics["view_block_bytes"], pump.block_bytes)


class _QuietPump:
    reads: list[tuple[int, int]] = []
    bytes = 0
    block_bytes = 0


class _Module:
    CONTRACT = mp4_layout_tail.CONTRACT


_KEEP = object()


class _Liar:
    """A layout object that reports one thing wrongly, to find out whether anything notices."""

    def __init__(self, truth: Any, fixture: Any, *, header: Any = _KEEP,
                 metrics: Any = _KEEP) -> None:
        self.header = truth.header if header is _KEEP else header
        if metrics is None:
            self.metrics = None
        else:
            merged = dict(truth.metrics)
            if metrics is not _KEEP:
                merged.update(metrics)
            fresh = metrics is _KEEP or "header_len" not in metrics
            if (self.header is not truth.header and self.header is not None and fresh
                    and merged is not None):
                merged["header_len"] = len(self.header)
            self.metrics = merged
        self.file_size = fixture.file_size

    def iter_spans(self, start: int, end: int):
        return iter(())


# --------------------------------------------------------------------------- the correction


class TestContractCorrection(_Base):
    """The one small change to serve38's contract, bounded to the case that needs it."""

    def faststart(self) -> tuple[Any, int, int]:
        module = double()
        file = module.build_file(video=8, middle=40, audio=8, pad=BLOCK)
        total = len(file["bytes"])
        layout = module.build_layout(file["bytes"][:file["head_len"]], total)
        assert layout is not None
        return layout, total, file["head_len"]

    async def test_a_faststart_layout_is_proved_exactly_as_before(self):
        layout, total, head_len = self.faststart()
        plain = playback_view.validate_layout(layout, total, BUDGET)
        anchored = playback_view.validate_layout(layout, total, BUDGET, head_len)
        self.assertEqual(plain, anchored, "the first variant's proof changed")
        self.assertEqual(len(plain), 2)
        with self.assertRaises(playback_view.LayoutRejected) as caught:
            playback_view.validate_layout(layout, total, BUDGET, 0)
        self.assertIn("uncovered extents", str(caught.exception),
                      "an anchor below the payload was accepted")

    async def test_an_anchor_that_promises_more_source_than_the_file_has_is_rejected(self):
        # The moved index is the only reason an anchor differs from the head length, and it can only be
        # lower: an anchor above the head would tile the payload onto bytes past the end of the file.
        with self.assertRaises(playback_view.LayoutRejected) as caught:
            playback_view._assert_tiling([(100, 10)], 64, 200, 100)
        self.assertIn("source window", str(caught.exception))
        playback_view._assert_tiling([(64, 136)], 64, 200, None)
        playback_view._assert_tiling([(48, 136)], 64, 200, 48)

    async def test_a_span_that_reaches_past_the_end_is_rejected(self):
        layout, total, head_len = self.faststart()
        over = _Anchored(layout, total, "past")
        with self.assertRaises(playback_view.LayoutRejected) as caught:
            playback_view.validate_layout(over, total, BUDGET, head_len)
        self.assertIn("span bounds", str(caught.exception))

    async def test_a_tail_layout_that_leaves_a_hole_is_rejected(self):
        fixture = key_case()
        layout, anchor, reason, _src = await self.decide(fixture)
        assert layout is not None, reason
        self.assertGreater(anchor, 0, "the fixture stopped moving the source window")
        for mode, message in (("hole", "payload not tiled"), ("overlap", "payload not tiled"),
                              ("past", "span bounds"), ("below", "span past bounds")):
            with self.subTest(mode=mode):
                liar = _Anchored(layout, fixture.file_size, mode)
                with self.assertRaises(playback_view.LayoutRejected) as caught:
                    playback_view.validate_layout(liar, fixture.file_size, BUDGET, anchor)
                self.assertIn(message, str(caught.exception))

    async def test_the_physical_window_is_checked_whatever_anchor_it_starts_from(self):
        # The proof that changed: same width, same contiguity, only the anchor differs.
        tiled = [(48, 136)]
        playback_view._assert_tiling(tiled, 64, 200, 48)
        playback_view._assert_tiling([(64, 136)], 64, 200, None)
        with self.assertRaises(playback_view.LayoutRejected) as gap:
            playback_view._assert_tiling([(56, 128)], 64, 200, 48)
        self.assertIn("uncovered extents", str(gap.exception))
        with self.assertRaises(playback_view.LayoutRejected) as overlap:
            playback_view._assert_tiling([(48, 137)], 64, 200, 48)
        self.assertIn("payload tail", str(overlap.exception))
        with self.assertRaises(playback_view.LayoutRejected):
            playback_view._assert_tiling([(48, 136), (48, 8)], 64, 200, 48)

    async def test_the_honest_tail_layout_is_the_one_that_tiles(self):
        fixture = key_case()
        layout, anchor, reason, _src = await self.decide(fixture)
        assert layout is not None, reason
        _digest, runs = playback_view.validate_layout(layout, fixture.file_size, BUDGET, anchor)
        self.assertEqual(runs, len(list(layout.iter_spans(len(layout.header),
                                                          fixture.file_size))))


class _Anchored:
    """A layout whose spans reach too far, leave a hole, or overlap: the tiling proof must see it."""

    def __init__(self, truth: Any, size: int, mode: str) -> None:
        self.header = truth.header
        self.metrics = getattr(truth, "metrics", {})
        self.file_size = size
        spans = [(off, length) for off, length in truth.iter_spans(len(truth.header), size)]
        if mode == "past":
            worst = max(range(len(spans)), key=lambda i: spans[i][0] + spans[i][1])
            off, _length = spans[worst]
            spans[worst] = (off, size - off + 1)
        elif mode == "hole":
            spans.pop(len(spans) // 2)
        elif mode == "overlap":
            off, length = spans[0]
            spans[0] = (off, length + 1)
        elif mode == "below":
            # Reaching under the anchor is a different fault from reaching past the end: the bytes it
            # names are the moved index, not media, and only the source window's floor can see it.
            off, length = spans[0]
            spans[0] = (0, off + length)
        elif mode != "plain":  # pragma: no cover - a test-authoring mistake
            raise AssertionError(mode)
        self._spans = spans

    def iter_spans(self, start: int, end: int):
        return iter(self._spans)


# --------------------------------------------------------------------------- limits


class TestBudgetThreadsAndCancellation(_Base):
    """Synchronous outside, asynchronous inside: neither side may block, pile up, or leak."""

    def _gated(self, src: sparse.SparseSource) -> asyncio.Event:
        gate = asyncio.Event()
        real = src.fetch

        async def gated(offset: int, length: int) -> bytes:
            await gate.wait()
            return await real(offset, length)

        src.fetch = gated  # type: ignore[assignment]
        return gate

    async def _call(self, src: sparse.SparseSource, fixture: Any,
                    key: str = FILE_KEY) -> tuple[Any, int, str]:
        return await tail_view.tail_layout(
            head=bytes(src(0, BLOCK)), total=fixture.file_size, budget=BUDGET, fetch=src.fetch,
            manager=self.mgr, file_key=key,
            stream_kwargs={"job_key": "acc1", "account_id": "acc1",
                           "playback_session_id": SESSION, "background": False}, ref=REF)

    async def test_the_event_loop_keeps_running_while_a_decision_waits(self):
        fixture = key_case()
        src = sparse.SparseSource(fixture)
        gate = self._gated(src)
        ticks = 0

        async def heartbeat() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.005)
                ticks += 1

        beat = asyncio.create_task(heartbeat())
        self.addCleanup(_cancel, beat)
        task = asyncio.create_task(self._call(src, fixture))
        await asyncio.sleep(0.2)
        self.assertGreater(ticks, 10, "the loop was blocked by a header read")
        self.assertLess(worker_threads() - self.threads, 2,
                        "the bridge spawned threads instead of using the loop's executor")
        gate.set()
        layout, anchor, reason = await asyncio.wait_for(task, 20)
        self.assertIsNotNone(layout, reason)
        self.assertEqual(anchor, fixture.payload)

    async def test_a_read_that_never_arrives_is_given_up_on(self):
        fixture = key_case()
        src = sparse.SparseSource(fixture)
        gate = self._gated(src)
        self.mgr.download_timeout_seconds = 0.05
        layout, anchor, reason = await self._call(src, fixture)
        self.assertIsNone(layout)
        self.assertEqual((anchor, reason), (0, "tail-timeout"))
        self.assertLessEqual(src.trips, 2, "a timed-out read kept asking for blocks")
        gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(tail_view._slots._value, tail_view.MAX_DECISIONS)

    async def test_a_cancelled_decision_leaves_no_work_behind(self):
        fixture = key_case()
        src = sparse.SparseSource(fixture)
        gate = self._gated(src)
        before = src.trips
        task = asyncio.create_task(self._call(src, fixture))
        await asyncio.sleep(0.15)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        gate.set()
        await asyncio.sleep(0.1)
        self.assertEqual(tail_view._slots._value, tail_view.MAX_DECISIONS,
                         "a cancelled decision kept its slot")
        self.assertEqual(worker_threads(), self.threads,
                         "the worker outlived the cancelled read")
        self.assertEqual([one.name for one in threading.enumerate()
                          if "tail" in one.name.lower()], [])
        self.assertLessEqual(src.trips, before + 2)

    async def test_only_two_files_are_decided_this_way_at_once(self):
        fixture = key_case()
        src = sparse.SparseSource(fixture)
        gate = self._gated(src)
        held = [asyncio.create_task(self._call(src, fixture, key=f"tg:chan:1:doc:{5000 + n}"))
                for n in range(tail_view.MAX_DECISIONS)]
        await asyncio.sleep(0.2)
        quiet = sparse.SparseSource(fixture)
        layout, anchor, reason = await tail_view.tail_layout(
            head=bytes(quiet(0, BLOCK)), total=fixture.file_size, budget=BUDGET,
            fetch=quiet.fetch, manager=self.mgr, file_key="tg:chan:1:doc:9999",
            stream_kwargs={}, ref=REF)
        self.assertIsNone(layout)
        self.assertEqual((anchor, reason), (0, "tail-busy"))
        self.assertEqual(quiet.requests, [], "a skipped decision still read the film")
        gate.set()
        for one in held:
            await asyncio.wait_for(one, 20)
        self.assertEqual(tail_view._slots._value, tail_view.MAX_DECISIONS)

    async def test_the_budget_is_charged_in_blocks_not_in_requested_bytes(self):
        """A tiny read at an unaligned position is a whole block of transfer; the pump says so."""
        pump = tail_view._Pump(manager=self.mgr, file_key=FILE_KEY, total=1 << 30,
                               fetch=None, stream_kwargs=None, budget=BLOCK * 2)
        pump._charge(1024, 8)
        pump._charge(1024 + BLOCK, 8)
        self.assertEqual(pump.block_bytes, BLOCK * 2, "adjacent headers were charged twice")
        with self.assertRaises(tail_view._Aborted):
            pump._charge(1 << 29, 8)
        self.assertEqual(pump.reason, "tail-budget")
        self.assertEqual(pump.block_bytes, BLOCK * 2, "a refused charge moved the union anyway")

    async def test_the_read_deadline_comes_from_the_manager_that_reads(self):
        self.mgr.download_timeout_seconds = 10.0
        self.mgr.timeout_retries = 2
        self.mgr.error_retries = 1
        self.assertEqual(tail_view._read_timeout(self.mgr), 40.0)
        self.mgr.timeout_retries = 12
        self.assertEqual(tail_view._read_timeout(self.mgr), tail_view.READ_CEILING_SECONDS)
        self.mgr.download_timeout_seconds = "nonsense"
        self.assertEqual(tail_view._read_timeout(self.mgr), min(60.0, 30.0 * 13))

    async def test_the_header_reads_belong_to_the_request_that_asked_for_them(self):
        """The pump runs on the request's loop with the request's context, not from a bare thread."""
        fixture = key_case()
        src = sparse.SparseSource(fixture)
        seen: list[tuple[str, Optional[str]]] = []
        real = src.fetch

        async def wrapped(offset: int, length: int) -> bytes:
            seen.append((transfer_priority.current_transfer_role(),
                         transfer_priority.current_playback_session_id()))
            return await real(offset, length)

        src.fetch = wrapped  # type: ignore[assignment]
        head = bytes(src(0, BLOCK))
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(SESSION):
            layout, anchor, reason = await tail_view.tail_layout(
                head=head, total=fixture.file_size, budget=BUDGET, fetch=src.fetch,
                manager=self.mgr, file_key=FILE_KEY,
                stream_kwargs={"job_key": "acc1", "account_id": "acc1",
                               "playback_session_id": SESSION, "background": False}, ref=REF)
        assert layout is not None, reason
        self.assertTrue(seen, "the decision read no blocks at all")
        self.assertEqual(set(seen), {("playback", SESSION)},
                         "header bytes were moved outside the playback request that needed them")

    async def test_a_source_that_overshares_is_refused_rather_than_trusted(self):
        """A transport returning more than was asked for is a fault, not a free window."""
        fixture = key_case()
        src = sparse.SparseSource(fixture)
        real = src.fetch

        async def greedy(offset: int, length: int) -> bytes:
            return await real(offset, min(length + 4096, fixture.file_size - offset))

        src.fetch = greedy  # type: ignore[assignment]
        layout, anchor, reason = await self._call(src, fixture)
        self.assertIsNone(layout)
        self.assertIn(reason, ("tail-read", "tail-refused", "tail-timeout"))


async def _cancel(task: "asyncio.Task") -> None:
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
