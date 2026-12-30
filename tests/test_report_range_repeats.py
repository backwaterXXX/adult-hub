"""Offline report tool for the range probe (Etap 3A / T8): CLI, windows and math.

Everything here is file-based: a temporary probe directory, a synthetic resolver
log, no database, no network, no real transfer ledger.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from common import range_probe
import tools.report_range_repeats as report


def event(kind, **fields) -> dict:
    payload = {"v": range_probe.EVENT_VERSION, "k": kind, "mat": "m1", "job": "job-a",
               "ts": 1_767_000_000.0, "conf": 1}
    payload.update(fields)
    return payload


def write_events(directory: Path, records, name: str = "events-1-aaaa.jsonl") -> Path:
    path = directory / name
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def run(argv: list[str]) -> tuple[int, str]:
    """Call the tool the way the operator does and keep what it printed."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = report.main(argv)
    return code, buffer.getvalue()


def moment(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


class TestParseTime(unittest.TestCase):
    def test_epoch_seconds_pass_through_unchanged(self):
        self.assertEqual(report.parse_time("1767000000"), 1_767_000_000.0)
        self.assertEqual(report.parse_time("1767000000.5"), 1_767_000_000.5)
        self.assertIsNone(report.parse_time(None))

    def test_a_naive_iso_moment_is_read_as_utc(self):
        self.assertEqual(report.parse_time("2026-02-01T00:00:00"), moment("2026-02-01T00:00:00"))
        self.assertEqual(report.parse_time("2026-02-01"), moment("2026-02-01T00:00:00"))

    def test_an_explicit_offset_is_converted_rather_than_overwritten(self):
        # The window is what an operator reads logs in; +02:00 must not silently
        # become UTC twice, or the report covers the wrong hours.
        self.assertEqual(report.parse_time("2026-02-01T02:00:00+02:00"),
                         moment("2026-02-01T00:00:00"))
        self.assertEqual(report.parse_time("2026-02-01T00:00:00+00:00"),
                         moment("2026-02-01T00:00:00"))
        self.assertEqual(report.parse_time("2026-02-01T00:00:00Z"),
                         moment("2026-02-01T00:00:00"))

    def test_nonsense_is_a_usage_error_instead_of_a_traceback(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(io.StringIO()):
                report.parse_time("last tuesday")


class TestMetricsLog(unittest.TestCase):
    def metrics_line(self, run_id, logged_at, provider, **extra) -> str:
        record = {"run_id": run_id, "logged_at": logged_at,
                  "background": {"provider_payload_bytes": provider,
                                 "cache_hit_bytes": provider // 2,
                                 "client_bytes": provider // 3}}
        record.update(extra)
        return f"2026-12-23 10:00:00 INFO transfer_metrics {json.dumps(record)}\n"

    def test_the_latest_line_of_each_run_is_the_one_reported(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "resolver.log"
            path.write_text(
                "unrelated noise\n"
                + self.metrics_line("r1", 100.0, 1_000)
                + self.metrics_line("r1", 200.0, 9_000)
                + self.metrics_line("r2", 150.0, 700, cumulative={"provider_payload_bytes": 700,
                                                                  "cache_hit_bytes": 0,
                                                                  "client_bytes": 0},
                                    background=None)
            )
            parsed = report.parse_metrics_log(str(path))
            self.assertEqual(parsed["bad_lines"], 0)
            self.assertEqual(sorted(parsed["runs"]), ["r1", "r2"])
            self.assertEqual(parsed["runs"]["r1"]["provider_payload_bytes"], 9_000,
                             "a later cumulative line replaces the earlier one")
            self.assertEqual(parsed["runs"]["r2"]["provider_payload_bytes"], 700)

    def test_a_broken_line_and_a_missing_file_are_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "resolver.log"
            path.write_text("transfer_metrics {not json}\n")
            self.assertEqual(report.parse_metrics_log(str(path))["bad_lines"], 1)
            missing = report.parse_metrics_log(str(Path(root) / "absent.log"))
            self.assertEqual(missing["error"], "FileNotFoundError")
            self.assertEqual(missing["runs"], {})


class TestReportCli(unittest.TestCase):
    def test_the_report_reads_a_probe_directory_offline(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [
                event("meta", size=1_000),
                event("net", s=0, e=600, b=600, a=1),
                event("net", s=0, e=600, b=600, a=2),
                event("net", s=500, e=1_000, b=500, a=1),
                event("hit", src="disk", s=0, e=100, b=600, h=100, job="job-b"),
            ])
            code, text = run([str(directory)])
            self.assertEqual(code, 0)
            self.assertIn("Range-repeat measurement report", text)
            self.assertIn("Confirmed materials:   1", text)
            # 1700 received, union 1000: 700 repeated, all of it inside one task
            # (the retry plus the overlapping seek); the disk hit stays on its layer.
            self.assertIn("1700 B (0.0000 GB) in 3 responses", text)
            self.assertIn("41.18% of received HTTP bytes (denominator: 1700 B)", text)
            self.assertIn("Layers are reported separately", text)
            self.assertIn("not a measured saving", text)

    def test_the_failed_attempts_are_visible_without_reading_the_json(self):
        with tempfile.TemporaryDirectory() as root:
            write_events(Path(root), [
                event("meta", size=100),
                event("net", s=0, e=100, b=0, a=1),
                event("net", s=0, e=100, b=100, a=2),
            ])
            code, text = run([str(Path(root))])
            self.assertEqual(code, 0)
            self.assertIn("in 2 responses (failed attempts with no bytes: 1)", text)
            totals = range_probe.summarize(range_probe.read_events([str(Path(root))])[0])["totals"]
            self.assertEqual(totals["http_attempts_failed"], 1)
            self.assertEqual(totals["repeated_bytes_total"], 0)

    def test_the_json_output_agrees_with_the_printed_numbers(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [
                event("meta", size=300),
                event("net", s=0, e=100, b=100, a=1),
                event("net", s=50, e=150, b=100, a=1),
                event("net", s=0, e=100, b=100, a=2, job="job-b"),
            ])
            target = directory / "report.json"
            code, text = run([str(directory), "--json", str(target)])
            self.assertEqual(code, 0)
            self.assertIn(f"JSON written: {target}", text)
            payload = json.loads(target.read_text(encoding="utf-8"))
            totals = payload["totals"]
            self.assertEqual(totals["received_http_bytes"], 300)
            self.assertEqual(totals["unique_http_bytes"], 150)
            self.assertEqual(totals["repeated_bytes_in_task"], 50)
            self.assertEqual(totals["repeated_bytes_across_tasks"], 100)
            self.assertEqual(totals["repeated_bytes_in_task"] + totals["repeated_bytes_across_tasks"],
                             totals["repeated_bytes_total"])
            self.assertEqual(payload["files"]["files"], 1)
            self.assertIn("generated_at", payload)

    def test_a_window_given_with_an_offset_cuts_the_right_hours(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [
                event("meta", size=1_000, ts=moment("2026-02-01T01:00:00")),
                event("net", s=0, e=600, b=600, a=1, ts=moment("2026-02-01T01:00:00")),
                event("net", s=0, e=400, b=400, a=1, ts=moment("2026-01-31T23:00:00")),
            ])
            _code, text = run([str(directory), "--since", "2026-02-01T02:00:00+02:00"])
            self.assertIn("in 1 responses", text)
            self.assertIn("600 B (0.0000 GB) in 1 responses", text)
            _code, text = run([str(directory), "--since", "2026-01-31T00:00:00",
                               "--until", "2026-02-02T00:00:00"])
            self.assertIn("in 2 responses", text)

    def test_top_limits_the_material_rows_and_zero_rows_are_skipped(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            for index in range(3):
                write_events(directory, [
                    event("meta", size=100, mat=f"mat-{index}"),
                    event("net", s=0, e=100, b=100 + index, a=1, mat=f"mat-{index}"),
                ], name=f"events-2-{index}.jsonl")
            _code, text = run([str(directory), "--top", "2"])
            self.assertIn("shown up to 2", text)
            self.assertEqual(sum(line.strip().startswith("material ") for line in text.splitlines()), 2)

    def test_one_typed_junk_line_never_aborts_the_report(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [
                event("meta", size=100),
                event("net", s=0, e=100, b=100, a=1),
            ])
            (directory / "events-3-bbbb.jsonl").write_text(
                json.dumps(event("net", s=0, e=100, b="lots", a=1)) + "\n"
                + json.dumps(event("net", s=0, e=100, b=["100"], a=1)) + "\n"
                + "half a line {\n",
                encoding="utf-8")
            code, text = run([str(directory)])
            self.assertEqual(code, 0)
            self.assertIn("bad lines: 3", text)
            self.assertIn("100 B (0.0000 GB) in 1 responses", text)

    def test_a_saturated_and_an_unreadable_file_are_coverage_lines(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("meta", size=10), event("net", s=0, e=10, b=10, a=1)])
            (directory / "events-4-sat.jsonl").write_text(
                json.dumps({"v": 1, "k": "sat", "ts": 1}) + "\n", encoding="utf-8")
            code, text = run([str(directory), str(directory / "absent.jsonl")])
            self.assertEqual(code, 0)
            self.assertIn("saturated: 1", text)

    def test_the_same_path_twice_does_not_double_the_bytes(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            path = write_events(directory, [event("meta", size=100),
                                           event("net", s=0, e=100, b=100, a=1)])
            _code, once = run([str(directory)])
            _code, twice = run([str(directory), str(path), str(path)])
            self.assertIn("in 1 responses", once)
            self.assertIn("in 1 responses", twice)
            self.assertIn("duplicate paths skipped: 2", twice)

    def test_the_demo_checks_its_own_arithmetic(self):
        code, text = run(["--demo"])
        self.assertEqual(code, 0)
        self.assertIn("expected received/unique/repeated = (300, 150, 150), got (300, 150, 150) -> OK",
                      text)

    def test_no_paths_and_no_demo_is_a_usage_error(self):
        with self.assertRaises(SystemExit) as caught:
            with contextlib.redirect_stderr(io.StringIO()):
                report.main([])
        self.assertEqual(caught.exception.code, 2)


if __name__ == "__main__":
    unittest.main()


class TestMetricsSavingsReport(unittest.TestCase):
    """The offline GB/% reading of the sharing ledger (ROADMAP 'Następnie 3').

    Synthetic ``transfer_metrics`` lines only - no ledger, no process, no database.
    """

    @staticmethod
    def window(*, joins=0, saved=0, cross=0, paid=0, ledger=True) -> dict:
        """One periodic ``delta``: what a single window moved.

        A cache hit is delivered traffic, so it is inside ``client_bytes`` while never
        being booked as a saving - the shape the ledger's own identity requires.
        """
        hits = saved // 2
        block = {"provider_payload_bytes": paid, "client_bytes": paid + saved + hits,
                 "cache_hit_bytes": hits}
        if ledger:
            block.update({"shared_fetch_joins": joins,
                          "shared_fetch_saved_bytes": saved,
                          "shared_fetch_cross_task_bytes": cross})
        return block

    @staticmethod
    def role(*, joins=0, saved=0, cross=0, paid=0, ledger=True) -> dict:
        block = {"provider_payload_bytes": paid, "client_bytes": paid + saved,
                 "cache_hit_bytes": 0}
        if ledger:
            block.update({"shared_fetch_joins": joins,
                          "shared_fetch_saved_bytes": saved,
                          "shared_fetch_cross_task_bytes": cross})
        return block

    def line(self, seq, delta, *, run_id="r1", cumulative=None, playback=None,
             background=None, with_seq=True) -> str:
        record = {"run_id": run_id, "logged_at": float(1_000 + seq), "window_s": 60.0,
                  "delta": delta,
                  "cumulative": delta if cumulative is None else cumulative}
        if with_seq:
            record["seq"] = seq
        if playback is not None:
            record["playback"] = playback
        if background is not None:
            record["background"] = background
        return f"2026-12-23 10:00:00 INFO transfer_metrics {json.dumps(record)}\n"

    def savings(self, *lines: str, run_id: str = "r1") -> dict:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "resolver.log"
            path.write_text("".join(lines), encoding="utf-8")
            parsed = report.parse_metrics_log(str(path))
            self.assertEqual(parsed["bad_lines"], 0)
            return parsed["runs"][run_id]["savings"]

    def test_a_window_of_proven_deltas_reads_as_gb_and_percent(self):
        block = self.savings(
            self.line(1, self.window(joins=2, saved=200, cross=200, paid=100)),
            self.line(2, self.window(joins=1, saved=100, cross=100, paid=100)),
        )
        self.assertTrue(block["measured"], block.get("reason"))
        self.assertEqual((block["shared_fetch_joins"], block["shared_fetch_saved_bytes"],
                          block["provider_payload_bytes"]), (3, 300, 200))
        # GB = bytes / 1e9, the unit this tool already prints, and never rounded away.
        self.assertAlmostEqual(block["shared_fetch_saved_bytes_gb"], 300 / 1e9, places=9)
        self.assertGreater(block["shared_fetch_saved_bytes_gb"], 0)
        # The denominator is would-be provider traffic: paid + avoided. Against
        # client_bytes the same event would read as 60 % of traffic, which counts the
        # serve the provider did pay as a saving.
        self.assertEqual(block["denominator"],
                         "shared_fetch_saved_bytes + provider_payload_bytes")
        self.assertEqual(block["denominator_bytes"], 500)
        self.assertAlmostEqual(block["pct_of_would_be_provider_traffic"], 60.0, places=4)
        self.assertEqual(block["seq"], [1, 2])
        self.assertTrue(block["cross_task"]["measured"])
        self.assertEqual(block["cross_task"]["shared_fetch_cross_task_bytes"], 300)

    def test_the_first_window_counts_and_cumulative_is_never_summed(self):
        # SEEK75 R3: line 1 has delta == cumulative, later lines are windows. Summing
        # ``cumulative`` instead would multiply the same bytes.
        block = self.savings(
            self.line(1, self.window(joins=1, saved=100, cross=100, paid=50),
                      cumulative=self.window(joins=1, saved=100, cross=100, paid=50)),
            self.line(2, self.window(joins=1, saved=100, cross=100, paid=50),
                      cumulative=self.window(joins=2, saved=200, cross=200, paid=100)),
        )
        self.assertEqual((block["shared_fetch_saved_bytes"],
                          block["provider_payload_bytes"]), (200, 100))
        self.assertAlmostEqual(block["pct_of_would_be_provider_traffic"], 66.6667, places=4)

    def test_a_release_without_the_ledger_is_no_data_and_not_a_zero(self):
        block = self.savings(
            self.line(1, self.window(paid=5_000, ledger=False)),
            self.line(2, self.window(paid=6_000, ledger=False)))
        self.assertFalse(block["measured"])
        self.assertEqual(block["status"], "no data")
        self.assertIn("predates the ledger", block["reason"])
        self.assertIsNone(block["pct_of_would_be_provider_traffic"])
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            report._print_metrics_savings({"runs": {"r1": {"savings": block}}})
        printed = text.getvalue()
        self.assertIn("NO DATA", printed)
        self.assertIn("Not a measured 0 %", printed)
        self.assertNotIn("0.0%", printed)

    def test_a_hole_in_the_sequence_is_no_data(self):
        block = self.savings(
            self.line(1, self.window(joins=1, saved=100, cross=100, paid=50)),
            self.line(3, self.window(joins=1, saved=100, cross=100, paid=50)))
        self.assertFalse(block["measured"])
        self.assertIn("continuous", block["reason"])

    def test_a_repeated_window_is_no_data(self):
        block = self.savings(
            self.line(1, self.window(joins=1, saved=100, cross=100, paid=50)),
            self.line(1, self.window(joins=1, saved=100, cross=100, paid=50)))
        self.assertFalse(block["measured"])
        self.assertIn("summed twice", block["reason"])

    def test_an_unorderable_window_is_no_data(self):
        block = self.savings(
            self.line(1, self.window(joins=1, saved=100, cross=100, paid=50),
                      with_seq=False))
        self.assertFalse(block["measured"])
        self.assertIn("no seq", block["reason"])

    def test_two_process_runs_are_not_folded_into_one_window(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "resolver.log"
            path.write_text(
                self.line(1, self.window(joins=1, saved=100, cross=100, paid=50),
                          run_id="r1")
                + self.line(2, self.window(joins=1, saved=100, cross=100, paid=50),
                            run_id="r1")
                # A restart zeroes the counters and the sequence: the first line of the
                # new run is a fresh series, never a continuation of the old one.
                + self.line(1, self.window(joins=4, saved=4_000, cross=4_000, paid=2_000),
                            run_id="r2"),
                encoding="utf-8")
            parsed = report.parse_metrics_log(str(path))
            first = parsed["runs"]["r1"]["savings"]
            second = parsed["runs"]["r2"]["savings"]
            self.assertEqual((first["lines"], first["shared_fetch_saved_bytes"]), (2, 200))
            self.assertEqual((second["lines"], second["shared_fetch_saved_bytes"]), (1, 4_000))

    def test_savings_without_task_identity_are_reported_unmeasured(self):
        # ``job_key == account_id`` is the production shape: the join is real but only
        # part of it is provably between tasks. The remainder must read as unmeasured.
        block = self.savings(
            self.line(1, self.window(joins=3, saved=300, cross=100, paid=100)))
        self.assertTrue(block["measured"])
        cross = block["cross_task"]
        self.assertFalse(cross["measured"])
        self.assertEqual(cross["status"], "no data")
        self.assertEqual(cross["shared_fetch_unattributed_bytes"], 200)
        self.assertIsNone(cross["pct_of_saved_bytes"])
        self.assertIsNone(cross["pct_of_would_be_provider_traffic"])
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            report._print_metrics_savings({"runs": {"r1": {"savings": block}}})
        printed = text.getvalue()
        self.assertIn("NOT MEASURED", printed)
        self.assertIn("must not be read as 0 %", printed)
        self.assertNotIn("between-task subset:      0", printed)

    def test_a_window_with_no_traffic_has_no_denominator(self):
        block = self.savings(self.line(1, self.window()))
        self.assertFalse(block["measured"])
        self.assertIn("nothing to divide", block["reason"])
        self.assertEqual(block["shared_fetch_saved_bytes"], 0)

    def test_more_cross_task_than_saved_bytes_is_a_mixed_source(self):
        block = self.savings(
            self.line(1, self.window(joins=1, saved=100, cross=150, paid=50)))
        self.assertFalse(block["measured"])
        self.assertIn("mixed or partial", block["reason"])
        # The refusal is explicit, so a reader cannot mistake the block for a measured 0.
        self.assertEqual(block["shared_fetch_saved_bytes"], 100)

    def test_roles_are_folded_from_their_own_cumulative_snapshots(self):
        block = self.savings(
            self.line(1, self.window(joins=2, saved=300, cross=300, paid=150),
                      playback=self.role(joins=1, saved=100, cross=100, paid=50),
                      background=self.role()),
            self.line(2, self.window(joins=1, saved=200, cross=200, paid=0),
                      playback=self.role(joins=2, saved=200, cross=200, paid=100),
                      background=self.role(joins=1, saved=100, cross=100, paid=50)))
        self.assertEqual((block["shared_fetch_joins"], block["shared_fetch_saved_bytes"],
                          block["provider_payload_bytes"]), (3, 500, 150))
        playback = block["roles"]["playback"]
        self.assertTrue(playback["measured"])
        # First snapshot is its own delta, second line differences against it: 100 + 100.
        self.assertEqual((playback["shared_fetch_joins"],
                          playback["shared_fetch_saved_bytes"],
                          playback["provider_payload_bytes"]), (2, 200, 100))
        background = block["roles"]["background"]
        self.assertTrue(background["measured"])
        self.assertEqual((background["shared_fetch_joins"],
                          background["shared_fetch_saved_bytes"]), (1, 100))

    def test_a_role_counter_that_regresses_is_not_a_series(self):
        block = self.savings(
            self.line(1, self.window(joins=1, saved=100, cross=100, paid=50),
                      playback=self.role(joins=1, saved=100, cross=100, paid=50),
                      background=self.role()),
            self.line(2, self.window(joins=1, saved=100, cross=100, paid=50),
                      playback=self.role(joins=0, saved=0, cross=0, paid=0),
                      background=self.role()))
        self.assertTrue(block["measured"])
        self.assertFalse(block["roles"]["playback"]["measured"])
        self.assertIn("non-monotonic", block["roles"]["playback"]["reason"])

    def test_metrics_lines_alone_drive_the_cli(self):
        # Production runs with the probe off, so the GB/% reading must not need probe
        # files: --metrics-log on its own has to work and stay offline.
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "resolver.log"
            log.write_text(
                self.line(1, self.window(joins=2, saved=200, cross=200, paid=100),
                          playback=self.role(joins=2, saved=200, cross=200, paid=100),
                          background=self.role()),
                encoding="utf-8")
            out = Path(root) / "savings.json"
            code, printed = run(["--metrics-log", str(log), "--json", str(out)])
            self.assertEqual(code, 0, printed)
            self.assertIn("transfer_metrics lines only", printed)
            self.assertIn("saved by sharing", printed)
            self.assertIn("share of would-be traffic", printed)
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["savings"]["r1"]["shared_fetch_saved_bytes"], 200)
            self.assertEqual(payload["savings"]["r1"]["roles"]["playback"]
                             ["pct_of_would_be_provider_traffic"], 66.6667)
            self.assertIn("generated_at", payload)

    def test_an_unreadable_metrics_log_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as root:
            code, printed = run(["--metrics-log", str(Path(root) / "absent.log")])
            self.assertEqual(code, 0, printed)
            self.assertIn("could not read metrics log", printed)
            self.assertIn("NO DATA", printed)


class TestMetricsSavingsGrossNet(unittest.TestCase):
    """net837: a share may only be published when the ledger can account for it.

    ``shared_fetch_saved_bytes`` is gross: one block booked for every reader a paid trip
    served. The provider traffic a run actually avoided is ``client_bytes`` minus
    ``provider_payload_bytes``. The two differ exactly by the payload no client ever
    received - a block re-fetched after eviction, read-ahead nobody demanded, a dropped
    tail - and a periodic log cannot say whether that payload would have been fetched
    without sharing, so a window carrying it has no trustworthy percentage.

    The refused numbers below are the ones a real run of the ledger produced (16 blocks x
    three readers through a 2-block cache): 30 trips = 30 720 B paid, 14 336 B of it never
    delivered, 49 152 B delivered, 32 joins = 32 768 B booked. The same three readers with
    sharing unavailable fetched 48 times = 49 152 B, so the net reduction was 18 432 B =
    37.5 %, while the tool published 51.6129 % of a 63 488 B denominator.

    Synthetic lines only - no ledger, no process, no database, no network.
    """

    BLOCK = 1024

    @staticmethod
    def window(*, joins=0, saved=0, cross=0, paid=0, unused=0, hits=0, delivered=None,
               ledger=True) -> dict:
        """One periodic ``delta`` built on the ledger's own identity.

        Every byte the provider sent either reached a client or is counted in ``unused``,
        and every delivered byte is paid, booked as a join, or an ordinary cache hit:
        ``client_bytes = delivered + saved + hits`` with ``delivered = paid - unused``.
        """
        block = {"provider_payload_bytes": paid,
                 "provider_dropped_bytes": 0,
                 "evicted_unused_bytes": unused,
                 "client_bytes": (max(0, paid - unused) if delivered is None else delivered)
                                 + saved + hits,
                 "cache_hit_bytes": hits}
        if ledger:
            block.update({"shared_fetch_joins": joins,
                          "shared_fetch_saved_bytes": saved,
                          "shared_fetch_cross_task_bytes": cross})
        return block

    @staticmethod
    def role(**kwargs) -> dict:
        return TestMetricsSavingsGrossNet.window(**kwargs)

    def line(self, seq, delta, *, playback=None, background=None, run_id="r1") -> str:
        record = {"run_id": run_id, "seq": seq, "logged_at": float(1_000 + seq),
                  "window_s": 300.0, "delta": delta, "cumulative": delta}
        if playback is not None:
            record["playback"] = playback
        if background is not None:
            record["background"] = background
        return f"2026-12-30 03:00:00 INFO transfer_metrics {json.dumps(record)}\n"

    def savings(self, *lines: str, run_id: str = "r1") -> dict:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "resolver.log"
            path.write_text("".join(lines), encoding="utf-8")
            parsed = report.parse_metrics_log(str(path))
            self.assertEqual(parsed["bad_lines"], 0)
            return parsed["runs"][run_id]["savings"]

    churn = {"joins": 32, "saved": 32 * BLOCK, "cross": 32 * BLOCK, "paid": 30 * BLOCK,
             "unused": 14 * BLOCK, "hits": 0}

    def test_a_window_that_re_fetched_shared_blocks_is_not_a_percentage(self):
        block = self.savings(self.line(1, self.window(**self.churn)))
        self.assertFalse(block["measured"], block)
        self.assertEqual(block["status"], "no data")
        self.assertIsNone(block["pct_of_would_be_provider_traffic"])
        # The refusal names the contradiction instead of rounding it away: 32 768 B booked
        # against a 49 152 - 30 720 = 18 432 B traffic gap, covered by the 14 336 B nobody
        # received.
        self.assertEqual((block["client_bytes"], block["provider_payload_bytes"],
                          block["shared_fetch_saved_bytes"],
                          block["provider_payload_never_delivered_bytes"]),
                         (49_152, 30_720, 32_768, 14_336))
        self.assertEqual(block["net_traffic_gap_bytes"], 18_432)
        self.assertIn("gross", block["reason"])
        self.assertNotIn("Not a measured 0 %", block["reason"])

    def test_the_refusal_keeps_every_raw_aggregate_visible_in_json_and_on_stdout(self):
        # No data must not mean "the counters are gone": the operator still sees what was
        # booked, what was paid and what never arrived.
        lines = (self.line(1, self.window(**self.churn),
                           playback=self.window(**self.churn),
                           background=self.window()),)
        block = self.savings(*lines)
        self.assertFalse(block["measured"])
        self.assertEqual(block["shared_fetch_joins"], 32)
        self.assertEqual(block["roles"]["playback"]["shared_fetch_saved_bytes"], 32 * self.BLOCK)
        self.assertEqual(block["roles"]["playback"]["client_bytes"], 49_152)
        # A role that booked nothing is still listed with its own counters, not dropped
        # from the statement an operator has to audit.
        self.assertEqual(block["roles"]["background"]["shared_fetch_saved_bytes"], 0)
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            report._print_metrics_savings({"runs": {"r1": {"savings": block}}})
        printed = text.getvalue()
        self.assertIn("NO DATA", printed)
        self.assertIn("Not a measured 0 %", printed)
        self.assertNotIn("51.6129", printed)
        self.assertIn("32768", printed)
        self.assertIn("30720", printed)

    def test_the_inflated_share_disappears_from_both_real_input_paths(self):
        # ``--metrics-log`` alone and a probe directory plus ``--metrics-log`` are the two
        # ways an operator reads this figure; neither may publish it.
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            log = directory / "resolver.log"
            log.write_text(
                self.line(1, self.window(**self.churn),
                          playback=self.window(**self.churn), background=self.window()),
                encoding="utf-8")
            write_events(directory, [event("meta", size=self.BLOCK),
                                     event("net", s=0, e=self.BLOCK, b=self.BLOCK, a=1)])
            out = directory / "savings.json"
            code, text = run(["--metrics-log", str(log), "--json", str(out)])
            self.assertEqual(code, 0, text)
            self.assertIn("NO DATA", text)
            self.assertNotIn("share of would-be traffic", text)
            self.assertIsNone(json.loads(out.read_text(encoding="utf-8"))
                              ["savings"]["r1"]["pct_of_would_be_provider_traffic"])
            code, text = run([str(directory), "--metrics-log", str(log)])
            self.assertEqual(code, 0, text)
            self.assertIn("Range-repeat measurement report", text)
            self.assertIn("run r1: NO DATA", text)
            self.assertNotIn("51.6129", text)

    def test_the_honest_ledger_still_publishes_its_share(self):
        # The P1-2 shape (verifyfix): three block reads served by two trips, one join, no
        # undelivered payload -> 1024 B of 3072 B would-be traffic. The bound is reached
        # from below, so the fix must not touch it.
        block = self.savings(self.line(
            1, self.window(joins=1, saved=self.BLOCK, cross=self.BLOCK, paid=2 * self.BLOCK),
            playback=self.window(joins=1, saved=self.BLOCK, cross=self.BLOCK,
                                 paid=2 * self.BLOCK),
            background=self.window()))
        self.assertTrue(block["measured"], block.get("reason"))
        self.assertEqual((block["shared_fetch_saved_bytes"], block["denominator_bytes"],
                          block["pct_of_would_be_provider_traffic"]),
                         (1024, 3072, 33.3333))
        self.assertTrue(block["roles"]["playback"]["measured"])

    def test_payload_that_arrived_after_the_window_boundary_stays_measured(self):
        # Read-ahead paid in window 1 is delivered and joined in window 2. Each window on
        # its own looks impossible (window 1 books a join before it delivers the bytes);
        # the series is exactly reconcilable, so the bound belongs to the summed deltas.
        first = self.window(paid=4 * self.BLOCK, delivered=self.BLOCK,
                            joins=1, saved=self.BLOCK, cross=self.BLOCK)
        second = self.window(delivered=3 * self.BLOCK, joins=1, saved=self.BLOCK,
                             cross=self.BLOCK)
        block = self.savings(self.line(1, first), self.line(2, second))
        self.assertTrue(block["measured"], block.get("reason"))
        self.assertEqual((block["lines"], block["shared_fetch_saved_bytes"],
                          block["provider_payload_bytes"], block["denominator_bytes"]),
                         (2, 2 * self.BLOCK, 4 * self.BLOCK, 6 * self.BLOCK))
        self.assertAlmostEqual(block["pct_of_would_be_provider_traffic"], 33.3333, places=4)

    def test_re_fetch_pressure_spread_over_windows_is_refused_on_the_series(self):
        # The same churn, logged as four periodic windows (8 joins and 8 192 B booked in
        # each, undelivered payload landing unevenly): summing the deltas first is what
        # lets the tool see 32 768 B booked against an 18 432 B gap.
        block = self.savings(
            self.line(1, self.window(joins=8, saved=8 * self.BLOCK, cross=8 * self.BLOCK,
                                     paid=8 * self.BLOCK, unused=2 * self.BLOCK)),
            self.line(2, self.window(joins=8, saved=8 * self.BLOCK, cross=8 * self.BLOCK,
                                     paid=8 * self.BLOCK, unused=4 * self.BLOCK)),
            self.line(3, self.window(joins=8, saved=8 * self.BLOCK, cross=8 * self.BLOCK,
                                     paid=7 * self.BLOCK, unused=5 * self.BLOCK)),
            self.line(4, self.window(joins=8, saved=8 * self.BLOCK, cross=8 * self.BLOCK,
                                     paid=7 * self.BLOCK, unused=3 * self.BLOCK)),
        )
        self.assertFalse(block["measured"])
        self.assertEqual((block["client_bytes"], block["provider_payload_bytes"],
                          block["shared_fetch_saved_bytes"], block["net_traffic_gap_bytes"]),
                         (49_152, 30_720, 32_768, 18_432))
        self.assertIsNone(block["pct_of_would_be_provider_traffic"])

    def test_a_role_may_not_be_rescued_by_another_roles_cache_hits(self):
        # Playback books 16 joins on 30 720 B of its own payload of which 14 336 B never
        # arrived, so its gap is 2 048 B. Background is clean: 8 192 B paid, 8 192 B booked,
        # 16 384 B of ordinary cache hits. Summed, the run sits 2 048 B inside its own bound
        # and would publish 38.7106 % - background's hits must not buy playback's silence.
        playback = self.window(joins=16, saved=16 * self.BLOCK, cross=16 * self.BLOCK,
                               paid=30 * self.BLOCK, unused=14 * self.BLOCK)
        background = self.window(joins=8, saved=8 * self.BLOCK, cross=8 * self.BLOCK,
                                 paid=8 * self.BLOCK, hits=16 * self.BLOCK)
        total = self.window(joins=24, saved=24 * self.BLOCK, cross=24 * self.BLOCK,
                            paid=38 * self.BLOCK, unused=14 * self.BLOCK,
                            hits=16 * self.BLOCK)
        self.assertEqual(total["client_bytes"] - total["provider_payload_bytes"], 26_624)
        block = self.savings(self.line(1, total, playback=playback, background=background))
        self.assertFalse(block["measured"], block)
        self.assertIn("playback", block["reason"])
        self.assertNotIn("38.7106", json.dumps(block))
        self.assertTrue(block["roles"]["background"]["measured"],
                        "a clean role must keep its own measurement")
        self.assertEqual(block["roles"]["background"]["pct_of_would_be_provider_traffic"], 50.0)
        self.assertFalse(block["roles"]["playback"]["measured"])
        self.assertIsNone(block["roles"]["playback"]["pct_of_would_be_provider_traffic"])
        self.assertEqual(block["roles"]["playback"]["shared_fetch_saved_bytes"],
                         16 * self.BLOCK)

    def test_booking_more_than_the_window_can_have_avoided_is_named_as_impossible(self):
        # 3 000 B booked, 2 000 B of delivered-minus-payload gap and only 500 B of payload
        # the counters show nobody received: 500 B of the booking has no explanation at all.
        block = self.savings(self.line(1, {"provider_payload_bytes": 1_000,
                                           "client_bytes": 3_000,
                                           "evicted_unused_bytes": 500,
                                           "cache_hit_bytes": 0,
                                           "shared_fetch_joins": 3,
                                           "shared_fetch_saved_bytes": 3_000,
                                           "shared_fetch_cross_task_bytes": 3_000}))
        self.assertFalse(block["measured"])
        self.assertIn("no explanation", block["reason"])
        self.assertEqual(block["shared_fetch_saved_bytes"], 3_000)

    def test_an_empty_or_untouched_window_still_reads_as_it_did(self):
        # Zero savings is a measurement, not a contradiction: nothing here may turn into a
        # refusal just because the window was quiet.
        block = self.savings(self.line(1, self.window(paid=5 * self.BLOCK)))
        self.assertTrue(block["measured"], block.get("reason"))
        self.assertEqual((block["shared_fetch_saved_bytes"],
                          block["pct_of_would_be_provider_traffic"]), (0, 0.0))

    def test_a_prewarm_handoff_leaves_the_summed_share_measured(self):
        # The release's own flag path: background prewarm pays for read-ahead it never
        # demands and hands the cached blocks to playback, so `background` ends the window
        # with more payload than delivered bytes and nothing booked (14 336 B saved over
        # 14 joins, 2 048 B of background payload left in cache). A role that booked no
        # saving has no booking to contradict, so it cannot disqualify the summed figure,
        # while its own line still refuses with the raw counters visible.
        block = self.savings(self.line(
            1, self.window(joins=14, saved=14 * self.BLOCK, cross=14 * self.BLOCK,
                           paid=18 * self.BLOCK, hits=4 * self.BLOCK, delivered=16 * self.BLOCK),
            playback=self.window(joins=14, saved=14 * self.BLOCK, cross=14 * self.BLOCK,
                                 paid=14 * self.BLOCK, hits=4 * self.BLOCK),
            background=self.window(paid=4 * self.BLOCK, delivered=2 * self.BLOCK)))
        self.assertTrue(block["measured"], block.get("reason"))
        self.assertEqual((block["shared_fetch_saved_bytes"], block["provider_payload_bytes"],
                          block["denominator_bytes"],
                          block["pct_of_would_be_provider_traffic"]),
                         (14_336, 18_432, 32_768, 43.75))
        self.assertTrue(block["roles"]["playback"]["measured"])
        self.assertEqual(block["roles"]["playback"]["pct_of_would_be_provider_traffic"], 50.0)
        self.assertFalse(block["roles"]["background"]["measured"])
        self.assertEqual((block["roles"]["background"]["shared_fetch_saved_bytes"],
                          block["roles"]["background"]["provider_payload_bytes"],
                          block["roles"]["background"]["client_bytes"]), (0, 4_096, 2_048))
