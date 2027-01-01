"""rcapi842: the properties the MP4 view tally has to keep to stay worth reading.

``mp4obs53`` added the counters; these cases hold the invariants the tally's meaning rests on
and that no other module states.  The two allowlists are one list — a name that drifts is
published as ``other`` and the reason an operator asked about disappears.  One read books one
fact, so a number is a count of reads and not of code paths.  A registry that cannot answer
still lets the record out, because telemetry never fails the transfer it describes.  The block
is cumulative rather than window-scoped, which is how an aggregator is meant to subtract it.

Nothing here needs Telegram, PostgreSQL, the network or a media file.
"""
from __future__ import annotations

import ast
import asyncio
import os
import pathlib
import shutil
import tempfile
import unittest
from unittest.mock import patch

from common import transfer_priority
from resolver import playback_view, transfer_metrics
from resolver.transfer_metrics import TransferMetrics, get_transfer_metrics

SESSION = "9b41d7c2-5f0e-4a13-8c77-0000rcapi842"
REF = "telegram:-1002003004005:7781:fictional-only"
FILE_KEY = "tg:chan:1:doc:57900"
TOTAL = 6 * 1024 * 1024
#: A window this module decides on; anything at or below ``SMALL_PROBE_BYTES`` is a probe.
BIG_WINDOW = 1024 * 1024
PROBE_WINDOW = 64 * 1024


def _boom(*_args, **_kwargs):
    """Something that must never be reached, or must never escape to the caller."""
    raise AssertionError("the tally must not be able to fail a read or a record")


class TallyNameLists(unittest.TestCase):
    """The allowlists are the whole contract: what is not named cannot be published."""

    def test_the_producer_and_the_publisher_name_the_same_things(self):
        # Two copies of one list exist because the publisher must not import the mechanism it
        # counts.  A name added to only one of them is silently published as ``other``.
        pairs = (
            ("qualify", set(playback_view.VIEW_QUALIFY_OUTCOMES),
             set(transfer_metrics._MP4_VIEW_QUALIFY_OUTCOMES)),
            ("raw", set(playback_view.VIEW_RAW_REASONS),
             set(transfer_metrics._MP4_VIEW_RAW_REASONS)),
        )
        for kind, producer, publisher in pairs:
            with self.subTest(names=kind):
                self.assertEqual(producer, publisher,
                                 f"{kind} names drifted apart: the tally would lose "
                                 f"{sorted(producer ^ publisher)} to other")

    def test_no_booking_site_invents_a_name_the_publisher_would_drop(self):
        # A new booking is a new log key, and an unlisted one reads as ``other`` forever.
        source = pathlib.Path(playback_view.__file__).read_text(encoding="utf-8")
        listed = set(playback_view.VIEW_QUALIFY_OUTCOMES) | set(playback_view.VIEW_RAW_REASONS)
        booked = set()
        for node in ast.walk(ast.parse(source)):
            if not (isinstance(node, ast.Call)
                    and getattr(node.func, "id", "") in ("_book_qualify", "_book_raw")):
                continue
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                booked.add(first.value)
        self.assertTrue(booked, "the tally's own booking sites vanished from the module")
        self.assertEqual(sorted(booked - listed), [],
                         "a booked name outside the allowlists can only ever be published as other")


class TallyBookingGuards(unittest.TestCase):
    """One read, one fact — and a tally that breaks stays a tally."""

    def setUp(self) -> None:
        playback_view.reset_state()
        self.addCleanup(playback_view.reset_state)
        # A pin writes a durable binding, and the production default path belongs to the resolver's
        # container: every case names its own ledger, as the binding tests do.
        self.ledger = tempfile.mkdtemp(prefix="rcapi842-tally-")
        self.addCleanup(shutil.rmtree, self.ledger, True)
        metrics = get_transfer_metrics()
        metrics.reset()
        self.addCleanup(metrics.reset)
        env = dict(os.environ)
        env[playback_view.binding_store.FLAG_BINDING_PATH] = os.path.join(self.ledger,
                                                                          "bindings.json")
        env[playback_view.FLAG_ENABLED] = "true"
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def block() -> dict:
        return get_transfer_metrics().mp4_view_record()

    def test_a_read_the_gate_handed_to_the_view_books_no_fallback(self):
        # The mirror of the booked reasons: a read that got its view is not a read that stayed
        # stored, or the fallback counts would not sum to the reads that qualified.
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(SESSION):
            choice = playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                                    offset=0, length=BIG_WINDOW)
        self.assertEqual(choice, playback_view.TRANSPORT_VIEW)
        record = self.block()
        self.assertEqual(record["qualify"], {"qualifies": 1})
        self.assertEqual(record["raw"], {})

    def test_a_session_bound_in_between_is_booked_once_on_the_deciding_path(self):
        # ``transport_choice`` said view, another connection of the session was answered from the
        # stored file in between, and ``select_view`` now has to say so.  This is the branch the
        # production caller reaches only in that race, so nothing has booked the window class here.
        pin_key = playback_view._pin_key(SESSION, ref=REF, file_key=FILE_KEY, total=TOTAL)
        playback_view._REGISTRY.pin(pin_key, playback_view._IDENTITY)
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(SESSION):
            self.assertIsNone(asyncio.run(playback_view.select_view(
                ref=REF, file_key=FILE_KEY, total=TOTAL, offset=0, length=BIG_WINDOW,
                fetch=_boom, manager=_boom)))
        record = self.block()
        self.assertEqual(record["raw"], {"pinned-identity": 1})
        self.assertEqual(record["qualify"], {})

    def test_the_registry_block_answers_what_bounded_the_window(self):
        # The reason the gauges are published at all: whether the retained-bytes ceiling or the
        # build ceiling is what stopped this window, read from the same line as the reasons.
        with transfer_priority.transfer_role("playback"), \
                transfer_priority.playback_session_id_context(SESSION):
            playback_view.transport_choice(ref=REF, file_key=FILE_KEY, total=TOTAL,
                                           offset=0, length=PROBE_WINDOW)
        record = self.block()
        self.assertEqual(record["raw"], {"probe": 1})
        self.assertEqual(record["registry"]["pins"], 1)
        self.assertIn("retained_bytes", record["registry"])

    def test_a_registry_that_cannot_answer_still_publishes_the_tally(self):
        # Losing the gauges must not lose the reasons with it, and must not raise into the
        # periodic emitter that asked for a record.
        metrics = get_transfer_metrics()
        metrics.note_mp4_view("qualifies")
        with patch.object(playback_view, "view_stats", _boom):
            record = metrics.mp4_view_record()
        self.assertEqual(record["qualify"], {"qualifies": 1})
        self.assertNotIn("registry", record)


class TallyCumulativeSemantics(unittest.TestCase):
    """The block counts since process start, exactly like every other field of the line."""

    def test_a_closed_window_does_not_reset_the_view_counts(self):
        metrics = TransferMetrics()
        metrics.note_mp4_view("qualifies")
        first = metrics.period_log_record()["mp4_view"]
        second = metrics.period_log_record()["mp4_view"]
        self.assertEqual(first["qualify"], {"qualifies": 1})
        self.assertEqual(second, first,
                         "a window-scoped view block would make the per-run_id subtraction wrong")
        metrics.note_mp4_view_raw("build-busy")
        grown = metrics.snapshot()["mp4_view"]
        self.assertEqual(grown["qualify"], {"qualifies": 1})
        self.assertEqual(grown["raw"], {"build-busy": 1})


if __name__ == "__main__":
    unittest.main()
