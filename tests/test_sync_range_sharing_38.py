"""What the background gateway's range sharing is worth, measured (ROADMAP "Następnie 3").

Three consumers of one aligned block — the shape FFmpeg produces against the loopback
range server, and the shape ``_start_range_server`` has always deduplicated — used to be
invisible: ``_inflight_blocks`` gated the block and emitted nothing, and the sync process
carried no ``transfer_metrics`` file at all. These tests hold the two figures apart against
a byte-counting fake resolver: the transfer that really happened, and the downloads that
never did. No network, no database, no media, no FFmpeg, no opt-in flag.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from resolver import transfer_metrics
from resolver.transfer_metrics import (
    SYNC_LINE_PREFIX,
    emit_sync_transfer_record,
    get_transfer_metrics,
)
import tools.report_sync_sharing as report
from tests.test_video_fingerprints_concurrent_blocks import ConcurrentRangeReaders
from tests.test_video_fingerprints_serving import PREFETCH, SIZE, SOURCE, VIDEO_ID

CONSUMERS = 3
ZEROED = {"blocks_fetched": 0, "transfer_bytes": 0, "shared_joins": 0, "saved_bytes": 0}


class environment:
    """One environment variable, restored exactly as it was found."""

    def __init__(self, name, value):
        self.name, self.value = name, value

    def __enter__(self):
        self.previous = os.environ.get(self.name)
        os.environ[self.name] = self.value

    def __exit__(self, *_exc):
        if self.previous is None:
            os.environ.pop(self.name, None)
        else:
            os.environ[self.name] = self.previous


def figures():
    return get_transfer_metrics().sync_ranges_snapshot()


class SyncRangeSharing(ConcurrentRangeReaders):
    """The gateway's ledger under the contended fake resolver, from a clean counter set."""

    def setUp(self):
        super().setUp()
        metrics = get_transfer_metrics()
        metrics.reset()
        self.addCleanup(metrics.reset)

    def three_on_one_block(self, start=0, end=31):
        results, errors = self.race(self.budget(), start, end, readers=CONSUMERS)
        self.assertEqual(errors, {})
        self.assertEqual(set(results), set(range(CONSUMERS)))
        return results

    def emitted(self):
        """One transfer-end record, as the sync worker writes it into its own log."""
        with self.assertLogs("resolver.transfer_metrics", level="INFO") as captured:
            record = emit_sync_transfer_record()
        self.assertIsNotNone(record)
        self.assertEqual(len(captured.output), 1)
        line = captured.output[0].split(SYNC_LINE_PREFIX, 1)[1].lstrip()
        self.assertEqual(json.loads(line), record)
        return record, captured.output[0]

    def report_of(self, text: str) -> dict:
        with tempfile.TemporaryDirectory(prefix="adult_hub_sharing_") as temp:
            path = Path(temp) / "sync.log"
            path.write_text(text, encoding="utf-8")
            return report.build(path)


class TestTheTwoFigures(SyncRangeSharing):
    def test_three_consumers_of_one_block_pay_once_and_avoid_two_downloads(self):
        self.three_on_one_block()

        self.assertEqual(self.resolver.per_block, {0: 1},
                         "the block reached the resolver more than once")
        self.assertEqual(figures(), {
            "blocks_fetched": 1,
            "transfer_bytes": PREFETCH,
            "shared_joins": CONSUMERS - 1,
            "saved_bytes": (CONSUMERS - 1) * PREFETCH,
        })

    def test_the_measured_number_survives_a_whole_transfer_into_the_report(self):
        self.three_on_one_block()
        _record, line = self.emitted()

        view = self.report_of(line + "\n")
        self.assertEqual(view["status"], "measured")
        run = next(iter(view["runs"].values()))
        self.assertTrue(run["measured"], "the avoided downloads came out as not measured")
        self.assertEqual(run["counters"], {
            "blocks_fetched": 1, "transfer_bytes": PREFETCH,
            "shared_joins": CONSUMERS - 1, "saved_bytes": (CONSUMERS - 1) * PREFETCH})

    def test_the_transfer_and_its_savings_never_move_a_role_figure(self):
        metrics = get_transfer_metrics()
        before = metrics.snapshot()
        self.assertEqual(before["sync_ranges"], ZEROED)

        self.three_on_one_block()

        after = metrics.snapshot()
        self.assertEqual(after["playback"], before["playback"],
                         "the playback role block moved with gateway traffic")
        self.assertEqual(after["background"], before["background"])
        self.assertEqual(after["totals"], before["totals"],
                         "the gateway widened the role totals")
        self.assertEqual(after["totals"]["shared_fetch_saved_bytes"], 0)
        self.assertEqual(after["playback"]["shared_fetch_joins"], 0)

    def test_measuring_costs_no_request_and_no_byte_beyond_the_shared_block(self):
        self.three_on_one_block()

        self.assertEqual([name for name, *_ in self.resolver.requests], ["HEAD", "GET"],
                         "the ledger asked the resolver for anything of its own")
        self.assertEqual(self.resolver.payload_bytes, PREFETCH)
        self.assertEqual(figures()["transfer_bytes"], PREFETCH)

    def test_a_reader_that_rereads_its_own_block_spares_nothing_extra(self):
        budget = self.budget()
        budget.fetch(0, 31)

        self.assertEqual(budget.fetch(0, 31), (31, SOURCE[0:32]))
        self.assertEqual(figures(), {
            "blocks_fetched": 1, "transfer_bytes": PREFETCH,
            "shared_joins": 0, "saved_bytes": 0})

    def test_a_leader_that_delivered_nothing_spares_nobody_a_download(self):
        self.module.block_attempts = lambda: 1
        self.resolver.fail_gets = 1

        results, _errors = self.race(self.budget(), 0, 31, readers=CONSUMERS)

        self.assertEqual(len(results), CONSUMERS - 1)
        self.assertEqual(self.resolver.per_block, {0: 2}, "the failed trip counted as paid")
        self.assertEqual(figures(), {
            "blocks_fetched": 1, "transfer_bytes": PREFETCH,
            "shared_joins": 1, "saved_bytes": PREFETCH},
            "a trip that delivered nothing booked a saving")

    def test_a_block_an_earlier_job_paid_for_is_not_booked_as_this_saving(self):
        cache_dir = self.root / "earlier-job"
        cache_dir.mkdir()
        directory = cache_dir / hashlib.sha256(
            f"earlier-job\0{VIDEO_ID}".encode("utf-8")).hexdigest()
        directory.mkdir()
        (directory / f"{PREFETCH}.range").write_bytes(SOURCE[PREFETCH:PREFETCH + PREFETCH])
        (directory / "usage.json").write_text(json.dumps(
            {"bytes_reserved": PREFETCH, "total_size": SIZE, "updated_at": 1.0}),
            encoding="utf-8")
        os.chmod(cache_dir, 0o700)

        budget = self.budget(cache_dir=str(cache_dir), cache_id="earlier-job")
        end, data = budget.fetch(PREFETCH, PREFETCH + 31)

        self.assertEqual((end, len(data)), (PREFETCH + 31, 32))
        self.assertEqual(self.resolver.per_block, {}, "a cached block was fetched again")
        self.assertEqual(figures(), ZEROED,
                         "bytes this process never paid for were booked as its own")


class TestTheLedgerLine(SyncRangeSharing):
    def test_the_first_record_delta_is_its_cumulative(self):
        self.three_on_one_block()

        record = get_transfer_metrics().sync_ranges_record()
        self.assertEqual(record["seq"], 1)
        self.assertEqual(record["delta"], record["cumulative"])
        self.assertEqual(record["cumulative"]["shared_joins"], CONSUMERS - 1)

    def test_a_quiet_transfer_writes_no_movement_of_its_own(self):
        self.three_on_one_block()
        budget = self.budget()
        budget.fetch(0, 31)
        first = get_transfer_metrics().sync_ranges_record()

        budget.fetch(0, 31)
        second = get_transfer_metrics().sync_ranges_record()

        self.assertEqual(second["seq"], first["seq"] + 1)
        self.assertEqual(second["delta"], ZEROED)
        self.assertEqual(second["cumulative"], first["cumulative"])

    def test_a_transfer_ends_with_exactly_one_line_on_the_metrics_logger(self):
        self.three_on_one_block()
        record, line = self.emitted()

        self.assertIn(SYNC_LINE_PREFIX, line)
        self.assertEqual(record["cumulative"]["shared_joins"], CONSUMERS - 1)
        self.assertEqual(set(record), {"run_id", "seq", "logged_at", "uptime_s",
                                       "cumulative", "delta"})
        self.assertEqual(len(record["run_id"]), 12, "the line carries no process identity")

    def test_the_silencing_switch_silences_the_line_and_keeps_the_counters(self):
        budget = self.budget()
        budget.fetch(0, 31)

        with environment("TRANSFER_METRICS_LOG_ENABLED", "false"):
            self.assertIsNone(emit_sync_transfer_record())
        self.assertEqual(figures()["blocks_fetched"], 1)



class TestARefusedLine(SyncRangeSharing):
    """A line the log destination refused is handed back, not burned (gate31 G31-1).

    ``sync_ranges_record`` closes a window as it returns it, so an emitter that loses the line
    would leave a hole in ``seq`` behind. The report fails closed on a hole, which is the right
    answer for a truncated log and the wrong answer for a writer that only stumbled: the whole
    run's figure is what a single refused line would cost.
    """

    def refusing(self):
        return mock.patch.object(transfer_metrics.logger, "info",
                                 side_effect=RuntimeError("the destination refused the line"))

    def second_block(self):
        results, errors = self.race(self.budget(), PREFETCH, PREFETCH + 31, readers=CONSUMERS)
        self.assertEqual(errors, {})
        return results

    def test_a_refused_line_hands_its_window_to_the_next_one(self):
        self.three_on_one_block()
        with self.refusing():
            self.assertIsNone(emit_sync_transfer_record())

        self.second_block()
        record, _line = self.emitted()

        self.assertEqual(record["seq"], 1, "the refused line burned a sequence number")
        self.assertEqual(record["delta"], figures(),
                         "the movement of the refused window sits in no delta at all")
        self.assertEqual(record["cumulative"], figures())

    def test_the_run_stays_measured_after_a_refused_line(self):
        self.three_on_one_block()
        with self.refusing():
            emit_sync_transfer_record()
        self.second_block()

        _record, line = self.emitted()
        run = next(iter(self.report_of(line + "\n")["runs"].values()))

        self.assertTrue(run["measured"], run.get("reason"))
        self.assertEqual(run["counters"], {
            "blocks_fetched": 2, "transfer_bytes": 2 * PREFETCH,
            "shared_joins": 2 * (CONSUMERS - 1),
            "saved_bytes": 2 * (CONSUMERS - 1) * PREFETCH},
            "a refused line cut its own movement out of the figure")

    def test_a_refused_line_still_leaves_the_counters_alone(self):
        self.three_on_one_block()

        with self.refusing():
            emit_sync_transfer_record()

        self.assertEqual(figures(), {
            "blocks_fetched": 1, "transfer_bytes": PREFETCH,
            "shared_joins": CONSUMERS - 1, "saved_bytes": (CONSUMERS - 1) * PREFETCH},
            "a log that could not be written moved the ledger it describes")

    def test_concurrent_emitters_book_every_window_exactly_once(self):
        emitters = 6
        self.resolver.gate.set()
        budget = self.budget()
        budget.load_size()
        errors: list[BaseException] = []

        def run(index: int) -> None:
            try:
                budget.fetch(0, 31)
                emit_sync_transfer_record()
            except BaseException as exc:
                errors.append(exc)

        with self.assertLogs("resolver.transfer_metrics", level="INFO") as captured:
            threads = [threading.Thread(target=run, args=(index,), daemon=True)
                       for index in range(emitters)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10.0)

        self.assertEqual(errors, [])
        self.assertEqual([thread for thread in threads if thread.is_alive()], [],
                         "an emitter was left waiting")
        lines = [json.loads(output.split(SYNC_LINE_PREFIX, 1)[1].lstrip())
                 for output in captured.output]
        self.assertEqual([line["seq"] for line in lines], list(range(1, emitters + 1)),
                         "parallel emissions lost a window or booked one twice")
        self.assertEqual({name: sum(line["delta"][name] for line in lines) for name in ZEROED},
                         figures(), "the written deltas do not add up to the ledger")
        run = next(iter(self.report_of("".join(line + "\n"
                                               for line in captured.output))["runs"].values()))
        self.assertTrue(run["measured"], run.get("reason"))


class TestTheReport(SyncRangeSharing):
    def line(self, seq: int, **counters) -> str:
        block = json.dumps({**ZEROED, **counters}, separators=(",", ":"))
        return (f'{SYNC_LINE_PREFIX} {{"run_id":"run-a","seq":{seq},"logged_at":1.0,'
                f'"cumulative":{block},"delta":{block}}}')

    def test_a_run_whose_sequence_jumps_refuses_its_own_number(self):
        view = self.report_of(
            self.line(1, blocks_fetched=1, transfer_bytes=PREFETCH,
                      shared_joins=2, saved_bytes=2 * PREFETCH) + "\n"
            + self.line(3, blocks_fetched=1) + "\n")

        run = next(iter(view["runs"].values()))
        self.assertFalse(run["measured"])
        self.assertIn("sequence", run["reason"])

    def test_a_log_that_starts_inside_a_run_refuses_the_earlier_movement(self):
        view = self.report_of(self.line(7, blocks_fetched=1, transfer_bytes=PREFETCH) + "\n")
        run = next(iter(view["runs"].values()))
        self.assertFalse(run["measured"])
        self.assertIn("starts inside", run["reason"])

    def test_a_line_from_a_release_without_this_ledger_is_a_reason_not_a_zero(self):
        older = json.dumps({"run_id": "run-a", "seq": 1, "logged_at": 1.0,
                            "cumulative": {}, "delta": {}}, separators=(",", ":"))
        view = self.report_of(f"{SYNC_LINE_PREFIX} {older}\n")

        run = next(iter(view["runs"].values()))
        self.assertFalse(run["measured"])
        self.assertIn("predate", run["reason"])

    def test_a_log_with_no_lines_reports_no_data_and_says_why(self):
        view = self.report_of("2026-12-30 [INFO] sync.runner: nothing to see here\n")

        self.assertEqual(view["status"], "NO DATA")
        self.assertIn(SYNC_LINE_PREFIX, view["reason"])

    def test_a_transfer_that_avoided_nothing_stays_a_measurement_of_zero(self):
        view = self.report_of(self.line(1, blocks_fetched=1, transfer_bytes=PREFETCH) + "\n")

        run = next(iter(view["runs"].values()))
        self.assertTrue(run["measured"])
        self.assertEqual(run["counters"]["saved_bytes"], 0)

    def test_a_saving_with_no_paid_block_of_its_own_is_refused(self):
        view = self.report_of(self.line(1, shared_joins=1, saved_bytes=PREFETCH) + "\n")

        run = next(iter(view["runs"].values()))
        self.assertFalse(run["measured"])
        self.assertIn("no block", run["reason"])

    def test_the_report_names_the_figures_it_cannot_measure(self):
        stated = " ".join(report.NOT_MEASURED)
        self.assertIn("earlier job", stated)
        self.assertIn("per task", stated)

    def test_the_tool_prints_both_figures_and_exits_zero(self):
        with tempfile.TemporaryDirectory(prefix="adult_hub_sharing_") as temp:
            path = Path(temp) / "sync.log"
            path.write_text(self.line(1, blocks_fetched=1, transfer_bytes=PREFETCH,
                                      shared_joins=2, saved_bytes=2 * PREFETCH) + "\n",
                            encoding="utf-8")
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                code = report.main([str(path)])

        text = printed.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("blocks fetched", text)
        self.assertIn("avoided downloads", text)
        self.assertIn("Not measured, never guessed:", text)

    def test_an_unreadable_log_is_a_refusal_not_a_crash(self):
        with tempfile.TemporaryDirectory(prefix="adult_hub_sharing_") as temp:
            printed = io.StringIO()
            with contextlib.redirect_stderr(printed):
                code = report.main([str(Path(temp) / "absent.log")])
        self.assertEqual(code, 2)
        self.assertIn("could not be read", printed.getvalue())


if __name__ == "__main__":
    unittest.main()
