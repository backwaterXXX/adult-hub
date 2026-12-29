"""finish836: a partially overlapping log set is disclosed, not silently trusted.

``revfinal-result.md`` §4 reproduced the counterexample: an exact copy of an event file is
deduplicated by ``_file_signature`` and disclosed (``duplicate_files``), but a *superset* - a
rotation that kept writing, or the same directory collected twice - has different bytes, so it
passed as a second measurement. The received denominator grew from 1500 B to 3500 B and
``in_task_pct`` jumped 0.0 % -> 57.14 % with no note at all, while the tool printed its caveat only
``if duplicate_files``.

Minimal repair, per the assignment: measure the overlap cheaply and say so. Nothing is merged and
nothing is dropped (a real retry and a real second task stay in the totals), no second pass over
the events is made and no pairwise file comparison is done - one hash of the first line and one
(first, last) stamp pair per file. When the overlap cannot be excluded the report states the
disjointness assumption, and when a sink's identical prefix or identical window does repeat the
report refuses to present its numbers as authoritative.

Synthetic files only: no gateway, no network, no database, no probe flag on a running service.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from common import range_probe
import tools.report_range_repeats as report


def event(kind, *, service="sync", pid=777, **fields) -> dict:
    payload = {"v": range_probe.EVENT_VERSION, "k": kind, "mat": "m1", "job": "job-a",
               "ts": 1_767_000_000.0, "conf": 1, "service": service, "pid": pid}
    payload.update(fields)
    return payload


def write_events(directory: Path, records, name: str) -> Path:
    path = directory / name
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def ingest(directory: Path) -> tuple[dict, dict]:
    """One streaming pass, exactly as the CLI runs it: totals plus ingestion stats."""
    stats = range_probe.new_stats()
    summary = range_probe.summarize(range_probe.iter_events([str(directory)], stats))
    return summary, stats


def cli(argv: list[str]) -> str:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        report.main(argv)
    return buffer.getvalue()


class OverlapIsMeasured(unittest.TestCase):
    def test_a_superset_rotation_is_flagged_without_dropping_either_file(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            window = [event("meta", size=150),
                      event("net", s=0, e=100, b=100, a=1, ts=1.0),
                      event("net", s=50, e=150, b=100, a=1, ts=2.0)]
            write_events(directory, window, "events-1-aaaa.jsonl")
            write_events(directory, window + [event("net", s=200, e=2000, b=1800, a=1, ts=3.0)],
                         "events-2-bbbb.jsonl")
            summary, stats = ingest(directory)
            self.assertEqual(stats["files"], 2, "neither file may be silently skipped")
            self.assertEqual(stats["duplicate_files"], 0)
            self.assertEqual(stats["multi_file_sinks"], 1)
            self.assertEqual(stats["overlapping_prefix_files"], 1,
                             "the second file starts at an event the first one already had")
            self.assertEqual(stats["shared_window_files"], 0)
            totals = summary["totals"]
            self.assertEqual(totals["received_http_bytes"], 2200,
                             "the events are kept, so the number is a bound and must be labelled")
            self.assertEqual(range_probe.summarize(
                range_probe.iter_events([str(directory / "events-1-aaaa.jsonl")]))
                ["totals"]["received_http_bytes"], 200,
                "the same directory measured once said 200 B; the copy of the window is now 2000 B")

    def test_an_identical_window_of_one_sink_is_flagged(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            edges = [event("net", s=0, e=100, b=100, a=1, ts=1.0),
                     event("net", s=0, e=100, b=100, a=2, ts=5.0)]
            write_events(directory, edges, "events-1-aaaa.jsonl")
            # Different bytes (one event added between the same two stamps) -> same window.
            write_events(directory, [edges[0], event("meta", size=150, ts=3.0), edges[1]],
                         "events-2-bbbb.jsonl")
            _, stats = ingest(directory)
            self.assertEqual(stats["shared_window_files"], 1)
            self.assertEqual(stats["duplicate_files"], 0)

    def test_disjoint_rotations_of_one_sink_only_assume_disjointness(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("net", s=0, e=100, b=100, a=1, ts=1.0)],
                         "events-1-aaaa.jsonl")
            write_events(directory, [event("net", s=100, e=200, b=100, a=1, ts=9.0)],
                         "events-2-bbbb.jsonl")
            _, stats = ingest(directory)
            self.assertEqual(stats["overlapping_prefix_files"], 0)
            self.assertEqual(stats["shared_window_files"], 0)
            self.assertEqual(stats["multi_file_sinks"], 1,
                             "several files per sink is still an assumption, not a proof")

    def test_one_file_per_sink_claims_nothing_and_warns_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("net", s=0, e=100, b=100, a=1, service="sync", pid=1)],
                         "events-1-aaaa.jsonl")
            write_events(directory, [event("net", s=0, e=100, b=100, a=1, service="resolver",
                                           pid=2)],
                         "events-2-bbbb.jsonl")
            _, stats = ingest(directory)
            self.assertEqual((stats["multi_file_sinks"], stats["overlapping_prefix_files"],
                              stats["shared_window_files"], stats["duplicate_files"]), (0, 0, 0, 0))
            printed = cli([str(directory)])
            self.assertNotIn("NOT AUTHORITATIVE", printed)
            self.assertNotIn("ASSUMES the files of one sink are disjoint", printed)

    def test_a_byte_identical_copy_still_deduplicates_and_is_not_double_flagged(self):
        import shutil

        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("meta", size=150),
                                     event("net", s=0, e=100, b=100, a=1, ts=1.0)],
                         "events-1-aaaa.jsonl")
            shutil.copy2(directory / "events-1-aaaa.jsonl", directory / "events-2-cccc.jsonl")
            _, stats = ingest(directory)
            self.assertEqual(stats["duplicate_files"], 1)
            self.assertEqual(stats["files"], 1)
            self.assertEqual((stats["overlapping_prefix_files"], stats["shared_window_files"],
                              stats["multi_file_sinks"]), (0, 0, 0))

    def test_legal_repeats_survive_the_pass_unchanged(self):
        # The same block paid twice by one task (a=1 then a=2) is the signal, and per-file
        # fingerprinting must not merge it away or split it.
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("net", s=0, e=700, b=700, a=1, ts=1.0),
                                     event("net", s=0, e=700, b=700, a=2, ts=2.0),
                                     event("net", s=700, e=1000, b=300, a=1, ts=3.0)],
                         "events-1-aaaa.jsonl")
            summary, stats = ingest(directory)
            totals = summary["totals"]
            self.assertEqual(stats["files"], 1)
            self.assertEqual(totals["http_responses"], 3)
            self.assertEqual(totals["received_http_bytes"], 1700)
            self.assertEqual(totals["unique_http_bytes"], 1000)
            self.assertEqual(totals["repeated_bytes_total"], 700)

    def test_the_pass_stays_one_read_per_file_with_per_file_memory(self):
        # Counters must come from the same single stream that yields the events: no second
        # ingestion, no per-file list of lines kept.
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("net", s=0, e=100, b=100, a=1, ts=float(i))
                                     for i in range(500)], "events-1-aaaa.jsonl")
            write_events(directory, [event("net", s=0, e=100, b=100, a=1, ts=float(i))
                                     for i in range(500, 900)], "events-2-bbbb.jsonl")
            stats = range_probe.new_stats()
            seen = 0
            for _ in range_probe.iter_events([str(directory)], stats):
                seen += 1
            self.assertEqual(seen, 900)
            self.assertEqual(stats["lines"], 900, "each line was parsed exactly once")
            self.assertEqual((stats["overlapping_prefix_files"], stats["shared_window_files"]),
                             (0, 0), "different windows of one sink are not an identical prefix")

    def test_the_new_counters_are_json_safe(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            write_events(directory, [event("net", s=0, e=100, b=100, a=1)], "events-1-aaaa.jsonl")
            _, stats = ingest(directory)
            self.assertIsInstance(json.loads(json.dumps(stats)), dict)


class ReportDisclosesWhatItCannotExclude(unittest.TestCase):
    def _run(self, files: dict[str, list[dict]]) -> str:
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            for name, records in files.items():
                write_events(directory, records, name)
            return cli([str(directory)])

    def test_a_partial_overlap_is_declared_not_authoritative(self):
        window = [event("meta", size=150),
                  event("net", s=0, e=100, b=100, a=1, ts=1.0)]
        printed = self._run({"events-1-aaaa.jsonl": window,
                             "events-2-bbbb.jsonl": window + [
                                 event("net", s=50, e=150, b=100, a=1, ts=2.0)]})
        self.assertIn("NOT AUTHORITATIVE", printed)
        self.assertIn("upper bounds", printed)
        self.assertIn("one fresh probe directory", printed)

    def test_several_files_of_one_sink_state_the_disjointness_assumption(self):
        printed = self._run({"events-1-aaaa.jsonl": [
                                event("net", s=0, e=100, b=100, a=1, ts=1.0)],
                            "events-2-bbbb.jsonl": [
                                event("net", s=100, e=200, b=100, a=1, ts=9.0)]})
        self.assertIn("ASSUMES the files of one sink are disjoint", printed)
        self.assertNotIn("NOT AUTHORITATIVE", printed,
                         "a clean rotation is not the same finding as an observed overlap")

    def test_a_single_file_makes_no_disjointness_claim(self):
        printed = self._run({"events-1-aaaa.jsonl": [
            event("net", s=0, e=100, b=100, a=1, ts=1.0)]})
        self.assertNotIn("ASSUMES the files of one sink are disjoint", printed)
        self.assertNotIn("NOT AUTHORITATIVE", printed)

    def test_the_demo_self_check_still_passes(self):
        self.assertEqual(report.main(["--demo"]), 0)


if __name__ == "__main__":
    unittest.main()
