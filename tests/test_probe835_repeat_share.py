"""The ROADMAP "Teraz 3" production row: repeated bytes split by request attempt,
the avoidable share with its denominator, and pid/service on every event.

Synthetic events only: no gateway, no network, no database, no probe flag in a
running service. The probe itself and the Compose wiring stay covered by
``tests/test_range_probe.py``.
"""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from common import range_probe


def net(job, start, end, received, attempt=1, ts=1.0, mat="m1", conf=1, **extra):
    event = {"v": range_probe.EVENT_VERSION, "k": "net", "job": job, "mat": mat,
             "ts": ts, "s": start, "e": end, "b": received, "a": attempt, "conf": conf}
    event.update(extra)
    return event


def meta(mat="m1", size=1_000):
    return {"v": range_probe.EVENT_VERSION, "k": "meta", "job": "j", "mat": mat,
            "ts": 0.5, "size": size, "conf": 1}


def totals_of(events):
    return range_probe.summarize(events)["totals"]


def raw_lines(directory: Path) -> list[dict]:
    records = []
    for path in sorted(directory.glob("events-*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            records.append(json.loads(line))
    return records


class TestAttemptSplit(unittest.TestCase):
    def test_a_retry_repaying_a_block_is_counted_separately_from_a_duplicate_fetch(self):
        # [0,600) fetched once, retried, then an overlapping window fetched by a
        # first attempt: 1700 received, 1000 unique, 700 repeated = 600 retry + 100 overlap.
        totals = totals_of([
            meta(),
            net("j", 0, 600, 600, 1, ts=1.0),
            net("j", 0, 600, 600, 2, ts=2.0),
            net("j", 500, 1000, 500, 1, ts=3.0),
        ])
        self.assertEqual(totals["received_http_bytes"], 1700)
        self.assertEqual(totals["unique_http_bytes"], 1000)
        self.assertEqual(totals["repeated_bytes_total"], 700)
        self.assertEqual(totals["repeated_bytes_retry_attempts"], 600)
        self.assertEqual(totals["repeated_bytes_overlapping_fetches"], 100)

    def test_the_attempt_split_adds_up_to_the_same_repeated_total(self):
        events = [meta(), net("a", 0, 700, 700, 1, ts=1.0), net("b", 100, 800, 700, 3, ts=2.0),
                  net("b", 600, 900, 300, 1, ts=3.0), net("a", 0, 400, 400, 2, ts=4.0)]
        totals = totals_of(events)
        self.assertEqual(
            totals["repeated_bytes_retry_attempts"] + totals["repeated_bytes_overlapping_fetches"],
            totals["repeated_bytes_total"])
        self.assertEqual(
            totals["repeated_bytes_in_task"] + totals["repeated_bytes_across_tasks"],
            totals["repeated_bytes_total"])
        self.assertTrue(range_probe.summarize(events)["invariants"]["retry_plus_overlap_equals_total"])

    def test_the_target_row_counts_responses_not_bytes(self):
        # probe72 §3 shape: 47,598 first attempts and 53 retries out of 47,651 = 0.11%.
        events = [meta()]
        events += [net("j", index, index + 1, 1, 1, ts=float(index)) for index in range(4)]
        events += [net("j", 100, 101, 1, 2, ts=90.0), net("j", 200, 201, 1, 3, ts=91.0)]
        totals = totals_of(events)
        self.assertEqual(totals["http_responses"], 6)
        self.assertEqual(totals["responses_with_attempt_gt1"], 2)
        self.assertEqual(totals["attempt_gt1_response_pct"], round(2 * 100.0 / 6, 4))

    def test_disjoint_blocks_repeated_by_a_retry_only_charge_the_retry(self):
        totals = totals_of([meta(), net("j", 0, 100, 100, 1, ts=1.0),
                            net("j", 100, 200, 100, 2, ts=2.0)])
        self.assertEqual(totals["repeated_bytes_total"], 0)
        self.assertEqual(totals["repeated_bytes_retry_attempts"], 0)
        self.assertEqual(totals["repeated_bytes_overlapping_fetches"], 0)

    def test_a_failed_attempt_without_bytes_never_enters_the_repeat_math(self):
        totals = totals_of([meta(), net("j", 0, 100, 0, 1, ts=1.0),
                            net("j", 0, 100, 100, 2, ts=2.0)])
        self.assertEqual(totals["repeated_bytes_total"], 0)
        self.assertEqual(totals["http_attempts_failed"], 1)
        self.assertEqual(totals["responses_with_attempt_gt1"], 1)


class TestSavingsStatement(unittest.TestCase):
    def test_savings_names_its_denominator_and_matches_the_bytes(self):
        summary = range_probe.summarize([
            meta(), net("j", 0, 600, 600, 1, ts=1.0), net("j", 0, 600, 600, 2, ts=2.0),
            net("j", 500, 1000, 500, 1, ts=3.0),
        ])
        savings = summary["savings"]
        totals = summary["totals"]
        self.assertTrue(savings["measured"])
        self.assertEqual(savings["avoidable_http_bytes"], 100)
        self.assertEqual(savings["denominator_bytes"], totals["received_http_bytes"])
        self.assertIn("background gateway", savings["denominator"])
        self.assertNotIn("provider", savings["denominator"])
        self.assertEqual(savings["pct_of_denominator"], round(100 * 100.0 / 1700, 4))

    def test_an_empty_window_says_no_data_instead_of_a_zero_saving(self):
        savings = range_probe.summarize([])["savings"]
        self.assertFalse(savings["measured"])
        self.assertEqual(savings["status"], "no data")
        self.assertEqual(savings["avoidable_http_bytes"], 0)

    def test_unconfirmed_identity_never_becomes_a_saving(self):
        # Bytes with no confirmed size stay out of the material math entirely.
        summary = range_probe.summarize([net("j", 0, 600, 600, 1, conf=0)])
        self.assertFalse(summary["savings"]["measured"])
        self.assertEqual(summary["coverage"]["unconfirmed_identity"]["received_http_bytes"], 600)


class TestProcessAttribution(unittest.TestCase):
    def test_every_written_event_carries_pid_and_service(self):
        with TemporaryDirectory() as root:
            env = {range_probe.ENV_ENABLED: "1", range_probe.ENV_DIR: root}
            probe = range_probe.new_probe(video_id="telegram:-100:1:9", cache_id="j1",
                                          environ=env, service="sync")
            self.assertIsNotNone(probe)
            probe.note_size(1_000)
            probe.note_network(0, 600, 600, 1)
            probe.note_network(0, 600, 600, 2)
            probe.note_local_read("disk", 0, 100, 100, 600)
            probe.note_reserve(600, 400)
            probe.note_refund(400)
            probe.note_end("done")
            records = raw_lines(Path(root))
            self.assertTrue(records)
            for record in records:
                if record["k"] == "sat":
                    continue
                self.assertEqual(record["pid"], os.getpid(), record)
                self.assertEqual(record["service"], "sync", record)
            net_records = [record for record in records if record["k"] == "net"]
            self.assertEqual([record["a"] for record in net_records], [1, 2])

    def test_the_saturation_marker_names_the_sink_it_belonged_to(self):
        with TemporaryDirectory() as root:
            env = {range_probe.ENV_ENABLED: "1", range_probe.ENV_DIR: root,
                   range_probe.ENV_MAX_LINES: "100"}
            probe = range_probe.new_probe(video_id="telegram:-100:1:9", cache_id="j1",
                                          environ=env, service="sync")
            probe.note_size(10)
            for index in range(120):
                probe.note_network(index * 10, index * 10 + 10, 10, 1)
            markers = [record for record in raw_lines(Path(root)) if record["k"] == "sat"]
            self.assertEqual(len(markers), 1)
            self.assertEqual(markers[0]["service"], "sync")
            self.assertEqual(markers[0]["pid"], os.getpid())

    def test_the_stated_limits_hold_even_with_pid_and_service_stamped(self):
        with TemporaryDirectory() as root:
            env = {range_probe.ENV_ENABLED: "1", range_probe.ENV_DIR: root,
                   range_probe.ENV_MAX_BYTES: "4096", range_probe.ENV_MAX_LINES: "100"}
            probe = range_probe.new_probe(video_id="telegram:-100:1:9", cache_id="j1",
                                          environ=env, service="sync")
            for index in range(400):
                probe.note_network(index * 10, index * 10 + 10, 10, 1)
            files = list(Path(root).glob("events-*.jsonl"))
            self.assertEqual(len(files), 1)
            self.assertLessEqual(files[0].stat().st_size, 4096)
            self.assertLessEqual(len(raw_lines(Path(root))), 101)  # events + one sat marker

    def test_no_path_host_or_identifier_leaks_into_a_record(self):
        with TemporaryDirectory() as root:
            env = {range_probe.ENV_ENABLED: "1", range_probe.ENV_DIR: root}
            probe = range_probe.new_probe(video_id="telegram:-100:secret-id:9", cache_id="j1",
                                          environ=env, service="/etc/passwd sync\nhost")
            probe.note_size(100)
            probe.note_network(0, 100, 100, 1)
            records = raw_lines(Path(root))
            self.assertTrue(records)
            labels = {record["service"] for record in records}
            self.assertEqual(len(labels), 1)
            label = labels.pop()
            self.assertTrue(label.isalnum(), f"{label!r} is not a plain role tag")
            self.assertLessEqual(len(label), range_probe.MAX_SERVICE_CHARS)
            for forbidden in ("/", "\n", "..", "telegram", "secret-id"):
                self.assertNotIn(forbidden, json.dumps(records))

    def test_process_rows_are_additive_and_never_double_the_repeated_bytes(self):
        events = [meta(),
                  net("a", 0, 600, 600, 1, ts=1.0, pid=11, service="sync"),
                  net("a", 0, 600, 600, 2, ts=2.0, pid=11, service="sync"),
                  net("b", 100, 700, 600, 1, ts=3.0, pid=22, service="sync")]
        summary = range_probe.summarize(events)
        rows = summary["processes"]
        totals = summary["totals"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row["received_http_bytes"] for row in rows),
                         totals["received_http_bytes"])
        self.assertEqual(sum(row["repeated_bytes_total"] for row in rows),
                         totals["repeated_bytes_total"])
        self.assertEqual(sum(row["responses_with_attempt_gt1"] for row in rows),
                         totals["responses_with_attempt_gt1"])
        self.assertTrue(summary["invariants"]["process_rows_add_up_to_total"])
        pid_11 = next(row for row in rows if row["pid"] == 11)
        self.assertEqual(pid_11["repeated_bytes_retry_attempts"], 600)
        self.assertEqual(pid_11["repeated_bytes_overlapping_fetches"], 0)

    def test_the_unconfirmed_material_does_not_leak_into_the_process_table(self):
        summary = range_probe.summarize([
            net("j", 0, 600, 600, 1, conf=0, pid=11, service="sync"),
            net("j", 0, 600, 600, 1, conf=1, pid=12, service="sync", mat="confirmed"),
            meta(mat="confirmed"),
        ])
        self.assertEqual([row["pid"] for row in summary["processes"]], [12])

    def test_the_service_label_is_bounded_and_well_formed(self):
        self.assertEqual(range_probe.service_label("sync"), "sync")
        self.assertEqual(range_probe.service_label("SYNC 8"), "SYNC8")
        self.assertEqual(range_probe.service_label("resolver/sync"), "resolversync")
        self.assertEqual(range_probe.service_label(""), range_probe.UNLABELLED)
        self.assertEqual(range_probe.service_label(None), range_probe.UNLABELLED)
        self.assertEqual(range_probe.service_label("x" * 200), "x" * range_probe.MAX_SERVICE_CHARS)
        self.assertEqual(range_probe.service_label("../etc"), "..etc")


class TestLegacyEventFiles(unittest.TestCase):
    def test_v1_events_still_measure_the_same_bytes_and_are_marked_unlabelled(self):
        legacy = [dict(event, v=1) for event in [
            meta(), net("j", 0, 600, 600, 1, ts=1.0), net("j", 0, 600, 600, 2, ts=2.0),
            net("j", 500, 1000, 500, 1, ts=3.0)]]
        summary = range_probe.summarize(legacy)
        totals = summary["totals"]
        self.assertEqual(totals["received_http_bytes"], 1700)
        self.assertEqual(totals["unique_http_bytes"], 1000)
        self.assertEqual(totals["repeated_bytes_total"], 700)
        self.assertEqual(totals["repeated_bytes_retry_attempts"], 600)
        self.assertEqual(totals["repeated_bytes_overlapping_fetches"], 100)
        attribution = summary["coverage"]["process_attribution"]
        self.assertEqual(attribution["labelled_processes"], 0)
        self.assertEqual(attribution["status"], "partial")
        # The meta line closes the identity before the rollup, so three events
        # are unlabelled rather than four.
        self.assertEqual(attribution["unlabelled_events"], 3)
        self.assertEqual(summary["processes"][0]["service"], range_probe.UNLABELLED)
        self.assertIsNone(summary["processes"][0]["pid"])

    def test_a_v1_directory_is_read_without_bad_lines_and_reports_no_process_data(self):
        with TemporaryDirectory() as root:
            Path(root, "events-1373061-cc5d1400.jsonl").write_text(
                "".join(json.dumps(dict(event, v=1)) + "\n" for event in [
                    meta(), net("j", 0, 100, 100, 1, ts=1.0)]), encoding="utf-8")
            events, stats = range_probe.read_events([root])
            self.assertEqual(stats["bad_lines"], 0)
            self.assertEqual(stats["files"], 1)
            self.assertEqual(range_probe.summarize(events)["coverage"]
                             ["process_attribution"]["labelled_processes"], 0)

    def test_mixing_v1_and_v2_files_never_counts_a_byte_twice(self):
        with TemporaryDirectory() as root:
            Path(root, "events-1-aaa.jsonl").write_text(
                json.dumps(dict(meta(), v=1)) + "\n"
                + json.dumps(dict(net("j", 0, 100, 100, 1, ts=1.0), v=1)) + "\n", encoding="utf-8")
            Path(root, "events-2-bbb.jsonl").write_text(
                json.dumps(net("j", 0, 100, 100, 1, ts=2.0, pid=22, service="sync")),
                encoding="utf-8")
            events, stats = range_probe.read_events([root, root])
            self.assertEqual(stats["duplicate_paths"], 2)
            totals = totals_of(events)
            self.assertEqual(totals["received_http_bytes"], 200)
            self.assertEqual(totals["repeated_bytes_total"], 100)
            self.assertEqual(totals["repeated_bytes_overlapping_fetches"], 100)

    def test_the_report_of_a_legacy_window_says_no_data_for_processes(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            directory.joinpath("events-1-aaa.jsonl").write_text(
                "".join(json.dumps(dict(event, v=1)) + "\n" for event in [
                    meta(), net("j", 0, 600, 600, 1, ts=1.0), net("j", 0, 600, 600, 2, ts=2.0)]),
                encoding="utf-8")
            tools = Path(range_probe.__file__).resolve().parents[1] / "tools" / "report_range_repeats.py"
            namespace: dict = {"__name__": "report_under_test", "__file__": str(tools)}
            code = compile(tools.read_text(encoding="utf-8"), str(tools), "exec")
            exec(code, namespace)
            import io
            import contextlib
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                namespace["main"]([str(directory)])
            text = buffer.getvalue()
            self.assertIn("NO DATA", text)
            self.assertIn("no pid/service", text)
            self.assertIn("retry attempts a>1", text)


if __name__ == "__main__":
    unittest.main()
