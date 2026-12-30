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
        """One periodic ``delta``: what a single window moved."""
        block = {"provider_payload_bytes": paid, "client_bytes": paid + saved,
                 "cache_hit_bytes": saved // 2}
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
