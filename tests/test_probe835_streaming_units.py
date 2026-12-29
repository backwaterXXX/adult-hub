"""probefix: the range probe ingests a window without pinning every event in RAM,
reads a copied/aliased file once, and reports the ROADMAP "Teraz 3" target row in
its own unit (bytes) rather than conflating a count with a byte percentage.

Synthetic files only: no gateway, no network, no database, no probe flag in a
running service. The existing ``test_probe835_repeat_share.py`` still owns the
attempt-split math and the savings denominator; this file covers the four
findings verify836 listed for ``probe.patch`` (RAM/streaming, duplicate windows,
units, sat attribution).
"""

import contextlib
import gc
import io
import json
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from tracemalloc import get_traced_memory as _traced, reset_peak as _reset_peak, start as _tm_start, stop as _tm_stop

from common import range_probe


def event(kind, **fields) -> dict:
    payload = {"v": range_probe.EVENT_VERSION, "k": kind, "mat": "m1", "job": "job-a",
               "ts": 1_767_000_000.0, "conf": 1}
    payload.update(fields)
    return payload


def write_events(directory: Path, records, name: str = "events-1-aaaa.jsonl") -> Path:
    path = directory / name
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


class TestStreamingIngestion(unittest.TestCase):
    def test_iter_events_is_a_lazy_generator_not_a_list(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("meta", size=100), event("net", s=0, e=100, b=100, a=1)])
            stats = range_probe.new_stats()
            stream = range_probe.iter_events([str(directory)], stats)
            # Nothing is parsed until the caller pulls: no whole-window list exists.
            self.assertIsInstance(stream, types.GeneratorType)
            self.assertEqual(stats["lines"], 0, "a lazy reader must not pre-read every line")
            self.assertEqual(stats["files"], 0)

    def test_read_events_still_hands_back_a_list_for_small_windows(self):
        with tempfile.TemporaryDirectory() as root:
            write_events(Path(root), [event("meta", size=100), event("net", s=0, e=100, b=100, a=1)])
            events, stats = range_probe.read_events([str(Path(root))])
            self.assertIsInstance(events, list)
            self.assertEqual(len(events), 2)

    def test_summarize_agrees_whether_the_events_are_a_list_or_a_stream(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [
                event("meta", size=1_000),
                event("net", s=0, e=600, b=600, a=1, ts=1.0),
                event("net", s=0, e=600, b=600, a=2, ts=2.0),
                event("net", s=500, e=1_000, b=500, a=1, ts=3.0),
            ])
            listed = range_probe.summarize(range_probe.read_events([str(directory)])[0])["totals"]
            stats = range_probe.new_stats()
            streamed = range_probe.summarize(range_probe.iter_events([str(directory)], stats))["totals"]
            for key in ("received_http_bytes", "unique_http_bytes", "repeated_bytes_total",
                        "repeated_bytes_in_task", "repeated_bytes_retry_attempts"):
                self.assertEqual(listed[key], streamed[key], key)
            self.assertEqual(streamed["received_http_bytes"], 1700)


class TestBoundedMemory(unittest.TestCase):
    def _write_hit_heavy(self, directory: Path, lines: int) -> Path:
        # Cache-hit / reservation lines are folded additively and never retained, so
        # they isolate the one regression we fixed: the reader no longer keeps a
        # list of every event while the report runs.
        records = [event("meta", size=10)]
        for index in range(lines):
            records.append(event("hit", src="disk", s=0, e=10, b=10, h=10,
                                 job=f"job-{index}", ts=1_767_000_000.0 + index))
        return write_events(directory, records, name="events-1-bbbb.jsonl")

    def test_streaming_peak_stays_below_the_materialising_peak(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            self._write_hit_heavy(directory, 60_000)
            gc.collect()
            _tm_start()
            _reset_peak()
            stats = range_probe.new_stats()
            stream_totals = range_probe.summarize(
                range_probe.iter_events([str(directory)], stats))["totals"]
            _, stream_peak = _traced()
            _tm_stop()

            gc.collect()
            _tm_start()
            _reset_peak()
            all_events = range_probe.read_events([str(directory)])[0]
            list_totals = range_probe.summarize(all_events)["totals"]
            _, list_peak = _traced()
            _tm_stop()

            self.assertEqual(stream_totals, list_totals, "streaming must not change the math")
            self.assertGreater(len(all_events), 60_000)
            # The list pins every event; the stream only holds what the union needs.
            self.assertLess(stream_peak, list_peak,
                            f"stream peak {stream_peak} !< list peak {list_peak}")
            self.assertLess(stream_peak, list_peak / 2,
                            "the whole-window list must not be resident under iter_events")

    def test_no_single_window_is_bounded_only_by_the_disk_limits(self):
        # A cheap guard against re-introducing an unbounded read: iter_events must not
        # expose a public way to pull every event into a list at once.
        self.assertTrue(callable(range_probe.iter_events))
        import inspect
        self.assertTrue(inspect.isgeneratorfunction(range_probe.iter_events))


class TestDuplicateIngestion(unittest.TestCase):
    def _window(self, directory: Path):
        write_events(directory, [
            event("meta", size=150),
            event("net", s=0, e=100, b=100, a=1, ts=1.0),
            event("net", s=50, e=150, b=100, a=1, ts=2.0),
        ], name="events-1-aaaa.jsonl")

    def test_a_byte_identical_copy_is_counted_once(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            self._window(directory)
            shutil.copy2(directory / "events-1-aaaa.jsonl", directory / "events-1-aaaa-copy.jsonl")
            stats = range_probe.new_stats()
            totals = range_probe.summarize(range_probe.iter_events([str(directory)], stats))["totals"]
            self.assertEqual(stats["duplicate_files"], 1)
            self.assertEqual(stats["files"], 1)
            # 200 received, union 150 -> 50 repeated; the copy must not double this.
            self.assertEqual(totals["received_http_bytes"], 200)
            self.assertEqual(totals["repeated_bytes_total"], 50)

    def test_a_hardlink_and_a_symlink_are_read_once(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            self._window(directory)
            original = directory / "events-1-aaaa.jsonl"
            os.link(original, directory / "events-9-hardlink.jsonl")
            os.symlink(original, directory / "events-9-alias.jsonl")
            stats = range_probe.new_stats()
            events = list(range_probe.iter_events([str(directory)], stats))
            received = range_probe.summarize(events)["totals"]["received_http_bytes"]
            self.assertEqual(received, 200, "neither the link nor the alias may add bytes")

    def test_a_real_second_measurement_is_never_dropped_as_a_duplicate(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            # Same range, a different timestamp: a genuine re-fetch, not a copy.
            write_events(directory, [
                event("meta", size=150), event("net", s=0, e=100, b=100, a=1, ts=1.0),
            ], name="events-1-aaaa.jsonl")
            write_events(directory, [
                event("meta", size=150), event("net", s=0, e=100, b=100, a=2, ts=9.0, job="job-b"),
            ], name="events-2-bbbb.jsonl")
            stats = range_probe.new_stats()
            totals = range_probe.summarize(range_probe.iter_events([str(directory)], stats))["totals"]
            self.assertEqual(stats["duplicate_files"], 0)
            self.assertEqual(totals["http_responses"], 2)
            self.assertEqual(totals["received_http_bytes"], 200)
            self.assertEqual(totals["repeated_bytes_total"], 100)

    def test_the_verify836_repro_does_not_silently_double_the_percent(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root) / "final-20261227"
            base.mkdir()
            self._window(base)
            shutil.copytree(base, Path(root) / "final-copy")
            stats = range_probe.new_stats()
            totals = range_probe.summarize(
                range_probe.iter_events([str(base), str(Path(root) / "final-copy")], stats))["totals"]
            self.assertEqual(stats["duplicate_files"], 1)
            self.assertEqual(totals["repeat_pct_of_received_http"], 25.0)  # 50/200, not 250/400


class TestUnitsAreSeparated(unittest.TestCase):
    def _summary(self):
        return range_probe.summarize([
            {"v": 2, "k": "meta", "mat": "m", "job": "j", "ts": 0.5, "size": 1000, "conf": 1},
            event("net", s=0, e=600, b=600, a=1, ts=1.0, mat="m", job="j"),
            event("net", s=500, e=1000, b=500, a=1, ts=2.0, mat="m", job="j"),
            event("net", s=0, e=100, b=100, a=2, ts=3.0, mat="m", job="j"),
        ])

    def test_the_target_row_reports_a_within_block_byte_percent(self):
        totals = self._summary()["totals"]
        # 1200 received, within-block repeats 200 -> 16.67% of BYTES (the "Teraz 3" unit).
        self.assertEqual(totals["repeated_bytes_in_task"], 200)
        self.assertEqual(totals["in_task_pct_of_received_http"], round(200 * 100.0 / 1200, 2))

    def test_retry_share_is_emitted_as_a_fraction_of_repeated_bytes(self):
        summary = self._summary()
        totals, savings = summary["totals"], summary["savings"]
        # a>1 re-paid 100 of the 200 repeated bytes = 50% of the repeats.
        self.assertEqual(totals["repeated_bytes_retry_attempts"], 100)
        self.assertEqual(totals["retry_pct_of_repeated_bytes"], round(100 * 100.0 / 200, 4))
        self.assertEqual(savings["retry_pct_of_repeated_bytes"], totals["retry_pct_of_repeated_bytes"])

    def test_the_byte_target_and_the_response_count_are_two_different_numbers(self):
        savings = self._summary()["savings"]
        self.assertEqual(savings["target_row_bytes_pct"], 16.67)          # bytes
        self.assertEqual(savings["target_row_response_count_pct"], round(1 * 100.0 / 3, 4))  # count
        self.assertIn("bytes", savings["target_row_bytes_unit"])
        self.assertIn("count", savings["target_row_response_count_unit"])


class TestSaturationAttribution(unittest.TestCase):
    def test_a_saturation_marker_is_attributed_to_its_service_and_pid(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("meta", size=10), event("net", s=0, e=10, b=10, a=1)])
            (directory / "events-777-cccc.jsonl").write_text(
                json.dumps({"v": 2, "k": "sat", "ts": 1.0, "pid": 777, "service": "sync"}) + "\n",
                encoding="utf-8")
            events, stats = range_probe.read_events([str(directory)])
            self.assertEqual(stats["saturated_files"], 1)
            self.assertEqual(stats["saturated_by_process"], {"sync|777": 1})

    def test_a_v1_marker_without_pid_is_still_counted_as_unlabelled(self):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "events-x.jsonl").write_text(
                json.dumps({"v": 1, "k": "sat", "ts": 1.0}) + "\n", encoding="utf-8")
            _events, stats = range_probe.read_events([str(Path(root))])
            self.assertEqual(stats["saturated_files"], 1)
            self.assertEqual(stats["saturated_by_process"], {f"{range_probe.UNLABELLED}|-1": 1})


class TestReportLabelsUnits(unittest.TestCase):
    def run_tool(self, argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self._report_main(argv)
        return code, buffer.getvalue()

    @staticmethod
    def _report_main(argv):
        import tools.report_range_repeats as report
        return report.main(argv)

    def test_the_report_prints_the_bytes_row_and_the_count_row_separately(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [
                event("meta", size=1000),
                event("net", s=0, e=600, b=600, a=1, ts=1.0),
                event("net", s=500, e=1000, b=500, a=1, ts=2.0),
                event("net", s=0, e=100, b=100, a=2, ts=3.0),
            ])
            code, text = self.run_tool([str(directory)])
            self.assertEqual(code, 0)
            self.assertIn("BYTES axes", text)
            self.assertIn("within-block (in-task)", text)
            self.assertIn("% of repeated bytes", text)
            self.assertIn("COUNT axis", text)
            self.assertIn("never 'confirms' the byte figure", text)

    def test_a_copied_directory_is_disclosed_in_the_header(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("meta", size=150), event("net", s=0, e=100, b=100, a=1, ts=1.0)])
            shutil.copy2(directory / "events-1-aaaa.jsonl", directory / "events-1-aaaa-copy.jsonl")
            _code, text = self.run_tool([str(directory)])
            self.assertIn("duplicate files skipped: 1", text)


if __name__ == "__main__":
    unittest.main()
