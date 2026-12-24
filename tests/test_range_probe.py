"""Etap 3A (T1/T8): the range probe measures repeated fetches without ever
changing what the gateway does, and the offline math splits received bytes into
unique and repeated parts per material, variant and task.
"""

import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from common import range_probe

from test_video_fingerprints_serving import FingerprintHarness, PREFETCH, SIZE, VIDEO_ID


def net(job, start, end, received, attempt=1, ts=1_767_000_000.0, mat="m1", conf=1):
    return {"v": range_probe.EVENT_VERSION, "k": "net", "job": job, "mat": mat,
            "ts": ts, "s": start, "e": end, "b": received, "a": attempt, "conf": conf}


def events_from(directory: Path) -> list[dict]:
    events, stats = range_probe.read_events([str(directory)])
    assert stats["bad_lines"] == 0, stats
    return events


class TestProbeEnvironment(unittest.TestCase):
    def test_the_probe_is_off_unless_the_flag_says_otherwise(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(range_probe.probe_enabled())
            self.assertIsNone(range_probe.new_probe(video_id=VIDEO_ID))
        with patch.dict(os.environ, {range_probe.ENV_ENABLED: "true"}):
            self.assertTrue(range_probe.probe_enabled())

    def test_tristate_flag_values(self):
        for raw, expected in (("1", True), ("0", False), ("ON", True), ("off", False),
                              ("yes", True), ("", False), ("maybe", False)):
            with self.subTest(raw=raw):
                self.assertEqual(range_probe._truthy(raw), expected)

    def test_the_event_directory_follows_the_cache_root_or_the_override(self):
        with patch.dict(os.environ, {range_probe.ENV_DIR: "/tmp/explicit-probe"}):
            self.assertEqual(range_probe.probe_directory("/tmp/cache"), "/tmp/explicit-probe")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(range_probe.probe_directory("/tmp/cache"), "/tmp/cache/_probe")
            self.assertIsNone(range_probe.probe_directory(None))

    def test_material_keys_separate_versions_variants_and_the_unknown(self):
        known = range_probe.material_id(VIDEO_ID, None, 1234)
        self.assertEqual(known, range_probe.material_id(VIDEO_ID, None, 1234))
        self.assertNotEqual(known, range_probe.material_id(VIDEO_ID, None, 1235))
        self.assertNotEqual(known, range_probe.material_id(VIDEO_ID, "alt_5002", 1234))
        self.assertNotEqual(known, range_probe.material_id(VIDEO_ID, None, None))
        self.assertNotEqual(known, range_probe.material_id("telegram:-100:9:9:9", None, 1234))

    def test_no_raw_identifier_survives_in_an_event(self):
        with TemporaryDirectory() as root:
            env = {range_probe.ENV_ENABLED: "1", range_probe.ENV_DIR: root}
            probe = range_probe.new_probe(video_id="telegram:-100:secret:9", variant="alt_1",
                                          cache_id="job-secret", environ=env)
            self.assertIsNotNone(probe)
            probe.note_size(4096)
            probe.note_network(0, 100, 100, 1)
            probe.note_end("done")
            payload = "\n".join(p.read_text() for p in Path(root).glob("events-*.jsonl"))
            self.assertNotIn("secret", payload)
            self.assertNotIn("alt_1", payload)
            self.assertNotIn("telegram", payload)


class TestSinkLimits(unittest.TestCase):
    def make(self, directory, **extra):
        env = {range_probe.ENV_ENABLED: "1", range_probe.ENV_DIR: str(directory)}
        env.update(extra)
        return range_probe.new_probe(video_id=VIDEO_ID, cache_id="j1", environ=env)

    def test_a_saturated_sink_stops_writing_without_losing_earlier_events(self):
        with TemporaryDirectory() as root:
            probe = self.make(root, **{range_probe.ENV_MAX_LINES: "100"})
            self.assertIsNotNone(probe)
            probe.note_size(10)
            for index in range(105):
                probe.note_network(index * 10, index * 10 + 10, 10, 1)
            events = events_from(Path(root))
            self.assertEqual(len(events), 100)  # the cap is the floor of the limit
            self.assertEqual([event["k"] for event in events[:2]], ["meta", "net"])
            files = list(Path(root).glob("events-*.jsonl"))
            self.assertIn('"k":"sat"', files[0].read_text())

    def test_stale_event_files_are_pruned_when_a_sink_opens(self):
        with TemporaryDirectory() as root:
            old = Path(root) / "events-123-deadbeef.jsonl"
            old.write_text("{}\n")
            long_ago = time.time() - 40 * 24 * 3600
            os.utime(old, (long_ago, long_ago))
            self.make(root)
            self.assertFalse(old.exists())

    def test_an_unusable_directory_disables_the_probe_instead_of_raising(self):
        probe = self.make("/proc/definitely-not-writable/probe")
        self.assertIsNone(probe)

    def test_a_closed_sink_never_raises_into_the_fetch(self):
        with TemporaryDirectory() as root:
            probe = self.make(root)
            probe.note_size(10)
            with probe._sink._lock:
                probe._sink._handle.close()
            probe.note_network(0, 10, 10, 1)  # would explode without the swallow
            probe.note_local_read("disk", 0, 5, 5, 10)
            probe.note_reserve(0, 10)
            probe.note_refund(4)
            probe.note_end("done")


class TestSummarizeMath(unittest.TestCase):
    def test_the_canonical_example_sums_300_unique_150_repeated_150(self):
        events = [net("job-1", 0, 100, 100), net("job-1", 50, 150, 100),
                  net("job-1", 0, 100, 100)]
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["received_http_bytes"], 300)
        self.assertEqual(totals["unique_http_bytes"], 150)
        self.assertEqual(totals["repeated_bytes_total"], 150)
        self.assertEqual(totals["repeated_bytes_in_task"], 150)
        self.assertEqual(totals["repeated_bytes_across_tasks"], 0)

    def test_the_same_three_ranges_from_three_tasks_are_across_task_repeats(self):
        events = [net("a", 0, 100, 100), net("b", 50, 150, 100), net("c", 0, 100, 100)]
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual((totals["received_http_bytes"], totals["unique_http_bytes"],
                          totals["repeated_bytes_total"]), (300, 150, 150))
        self.assertEqual(totals["repeated_bytes_in_task"], 0)
        self.assertEqual(totals["repeated_bytes_across_tasks"], 150)
        self.assertEqual(totals["repeated_bytes_in_task"]
                         + totals["repeated_bytes_across_tasks"],
                         totals["repeated_bytes_total"])

    def test_disjoint_ranges_repeat_nothing(self):
        events = [net("a", 0, 100, 100), net("a", 100, 200, 100)]
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["repeated_bytes_total"], 0)
        self.assertEqual(totals["unique_http_bytes"], 200)

    def test_a_short_response_counts_only_the_bytes_that_arrived(self):
        events = [net("a", 0, 100, 60), net("a", 0, 100, 100)]
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["received_http_bytes"], 160)
        self.assertEqual(totals["unique_http_bytes"], 100)
        self.assertEqual(totals["repeated_bytes_total"], 60)

    def test_a_zero_byte_attempt_counts_as_a_request_not_as_bytes(self):
        events = [net("a", 0, 100, 0), net("a", 0, 100, 100)]
        summary = range_probe.summarize(events)
        self.assertEqual(summary["totals"]["received_http_bytes"], 100)
        self.assertEqual(list(summary["materials"].values())[0]["http_attempts_failed"], 1)

    def test_layers_report_separately_and_cache_hits_leave_the_repeat_math(self):
        events = [
            net("a", 0, 100, 100),
            {"v": 1, "k": "hit", "job": "b", "mat": "m1", "ts": 1, "src": "disk",
             "s": 0, "e": 50, "b": 100, "h": 50, "conf": 1},
            {"v": 1, "k": "resv", "job": "a", "mat": "m1", "ts": 1, "s": 0, "b": 100, "conf": 1},
            {"v": 1, "k": "refund", "job": "a", "mat": "m1", "ts": 1, "b": 40, "conf": 1},
        ]
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["received_http_bytes"], 100)
        self.assertEqual(totals["repeated_bytes_total"], 0)
        self.assertEqual(totals["cache_hit_bytes"], 50)
        self.assertEqual(totals["local_disk_read_bytes"], 100)
        self.assertEqual(totals["reserved_bytes"], 100)
        self.assertEqual(totals["refunded_bytes"], 40)

    def test_unconfirmed_identity_never_merges_into_a_material_group(self):
        events = [net("a", 0, 100, 100, conf=0), net("b", 0, 100, 100, conf=1)]
        summary = range_probe.summarize(events)
        self.assertEqual(summary["totals"]["received_http_bytes"], 100)
        unconfirmed = summary["coverage"]["unconfirmed_identity"]
        self.assertEqual(unconfirmed["received_http_bytes"], 100)
        self.assertEqual(unconfirmed["jobs"], ["a"])

    def test_the_window_drops_events_outside_it(self):
        base = net("a", 0, 100, 100)
        late = dict(base, ts=base["ts"] + 10_000)
        totals = range_probe.summarize([base, late], until=base["ts"] + 1)["totals"]
        self.assertEqual(totals["received_http_bytes"], 100)

    def test_unparsable_lines_and_saturated_files_are_coverage_stats_not_errors(self):
        with TemporaryDirectory() as root:
            victim = Path(root) / "events-1-aaaa.jsonl"
            victim.write_text('{"v":1,"k":"net","mat":"m","job":"j","ts":1,"s":0,"e":5,'
                              '"b":5,"conf":1}\nnot-json\n{"v":2,"x":1}\n{"v":1,"k":"sat"}\n')
            events, stats = range_probe.read_events([root])
            self.assertEqual(len(events), 1)
            self.assertEqual(stats["bad_lines"], 2)
            self.assertEqual(stats["saturated_files"], 1)


class TestBudgetHooks(FingerprintHarness):
    """The gateway keeps working identically with the probe on; only events differ."""

    def probe_env(self, **extra):
        env = {range_probe.ENV_ENABLED: "1",
               range_probe.ENV_DIR: str(self.root / "probe")}
        env.update(extra)
        return patch.dict(os.environ, env)

    def test_a_disabled_probe_leaves_no_directory_and_no_trace(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(range_probe.ENV_ENABLED, None)
            os.environ.pop(range_probe.ENV_DIR, None)
            budget = self.cached_budget()
            budget.fetch(0, 31)
            budget.close_probe("done")
        self.assertFalse((self.root / "probe").exists())
        with open(budget.usage_path, encoding="utf-8") as handle:
            self.assertEqual(sorted(json.load(handle)),
                             ["bytes_reserved", "total_size", "updated_at"])

    def test_a_measured_fetch_records_size_reservation_and_the_aligned_block(self):
        with self.probe_env():
            budget = self.cached_budget()
            budget.fetch(0, 31)
            budget.close_probe("done")
        events = events_from(self.root / "probe")
        kinds = [event["k"] for event in events]
        self.assertEqual(kinds, ["meta", "resv", "net", "hit", "fin"])
        reserve = events[1]
        self.assertEqual((reserve["k"], reserve["s"], reserve["b"]), ("resv", 0, PREFETCH))
        fetched = events[2]
        self.assertEqual((fetched["s"], fetched["e"], fetched["b"], fetched["a"]),
                         (0, PREFETCH, PREFETCH, 1))
        self.assertEqual((fetched["e"] - fetched["s"]), self.module.PREFETCH_BYTES)
        self.assertEqual(fetched["mat"], events[0]["mat"])
        self.assertEqual(events[0]["size"], SIZE)

    def test_a_retried_truncated_response_repeats_bytes_within_the_task(self):
        self.resolver.drop_bytes = 16
        with self.probe_env():
            with patch.dict(os.environ, {"PHASH_BLOCK_ATTEMPTS": "2"}):
                with self.assertRaisesRegex(RuntimeError, "failed after 2 attempt"):
                    self.cached_budget().fetch(0, 31)
        events = events_from(self.root / "probe")
        fetched = [event for event in events if event["k"] == "net"]
        self.assertEqual([(e["b"], e["a"]) for e in fetched],
                         [(PREFETCH - 16, 1), (PREFETCH - 16, 2)])
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["received_http_bytes"], 2 * (PREFETCH - 16))
        self.assertEqual(totals["repeated_bytes_total"], PREFETCH - 16)
        self.assertEqual(totals["repeated_bytes_in_task"], PREFETCH - 16)
        self.assertEqual(totals["repeated_bytes_across_tasks"], 0)

    def test_a_warm_resume_counts_cache_hits_instead_of_a_second_fetch(self):
        with self.probe_env():
            first = self.cached_budget()
            first.fetch(0, 31)
            first.close_probe("done")
            second = self.cached_budget()
            second.fetch(0, 31)
            second.close_probe("done")
        events = events_from(self.root / "probe")
        fetched = [event for event in events if event["k"] == "net"]
        self.assertEqual(len(fetched), 1, "the block crossed processes once")
        hits = [event for event in events if event["k"] == "hit"]
        self.assertEqual([(h["src"], h["h"], h["b"]) for h in hits],
                         [("disk", 32, PREFETCH), ("disk", 32, PREFETCH)])
        self.assertEqual(len([event for event in events if event["k"] == "fin"]), 2)
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["repeated_bytes_total"], 0)
        self.assertEqual(totals["cache_hit_bytes"], 64)

    def test_three_concurrent_tasks_on_one_material_repeat_across_tasks(self):
        with self.probe_env():
            for cache_id in ("job-a", "job-b", "job-c"):
                self.cached_budget(cache_id=cache_id).fetch(0, 31)
        events = events_from(self.root / "probe")
        summary = range_probe.summarize(events)
        self.assertEqual(len(summary["materials"]), 1)
        totals = summary["totals"]
        self.assertEqual(totals["received_http_bytes"], 3 * PREFETCH)
        self.assertEqual(totals["unique_http_bytes"], PREFETCH)
        self.assertEqual(totals["repeated_bytes_total"], 2 * PREFETCH)
        self.assertEqual(totals["repeated_bytes_in_task"], 0)
        self.assertEqual(totals["repeated_bytes_across_tasks"], 2 * PREFETCH)
        self.assertEqual(totals["repeat_pct_of_received_http"], 66.67)
        self.assertEqual(totals["jobs"], 3)

    def test_a_second_variant_never_merges_with_the_original(self):
        with self.probe_env():
            self.cached_budget(cache_id="job-a").fetch(0, 31)
            self.cached_budget(cache_id="job-b", variant="alt_7").fetch(0, 31)
        summary = range_probe.summarize(events_from(self.root / "probe"))
        self.assertEqual(len(summary["materials"]), 2)
        for entry in summary["materials"].values():
            self.assertEqual(entry["repeated_bytes_total"], 0)

    def test_disjoint_blocks_of_one_material_repeat_nothing(self):
        with self.probe_env():
            budget = self.cached_budget()
            budget.fetch(0, 31)
            budget.fetch(PREFETCH, PREFETCH + 31)
            budget.fetch(2 * PREFETCH, 2 * PREFETCH + 31)
        totals = range_probe.summarize(events_from(self.root / "probe"))["totals"]
        self.assertEqual(totals["repeated_bytes_total"], 0)
        self.assertEqual(totals["http_responses"], 3)

    def test_a_deferred_block_refunds_its_reservation_without_a_transfer(self):
        # A real deferral is a 425 carrying x-adult-hub-deferred: the pre-charge
        # comes back and zero media bytes crossed the wire.
        original_stream = self.resolver.stream

        def deferred_stream(method, url, headers=None, timeout=None):
            response = original_stream(method, url, headers=headers, timeout=timeout)
            if method == "GET":
                response.status_code = 425
                response.headers = {"x-adult-hub-deferred": "playback"}
            return response

        self.resolver.stream = deferred_stream
        with self.probe_env():
            with self.assertRaises(self.module.PlaybackDeferred):
                self.cached_budget().fetch(0, 31)
        events = events_from(self.root / "probe")
        fetched = [event for event in events if event["k"] == "net"]
        self.assertEqual([event["b"] for event in fetched], [0])
        self.assertTrue([event for event in events if event["k"] == "refund"],
                        "the pre-charge came back")
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["received_http_bytes"], 0)
        self.assertEqual(totals["reserved_bytes"] - totals["refunded_bytes"], 0)

    def test_a_full_run_marks_the_probe_closed_once(self):
        # FFmpeg is faked but the loopback server is real, so the reads go
        # through the same fetch path production uses: two aligned blocks are
        # downloaded once and every later seek is served from the disk cache.
        self.subprocess.probe_range = (0, 2 * PREFETCH - 1)
        with self.probe_env():
            outcome = self.phash(cache_dir=str(self.root), cache_id="job-full",
                                 variant=None)
        self.assertTrue(outcome[0])
        events = events_from(self.root / "probe")
        finished = [event for event in events if event["k"] == "fin"]
        self.assertEqual([event["st"] for event in finished], ["done"])
        fetched = sorted((event["s"], event["e"]) for event in events if event["k"] == "net")
        self.assertEqual(fetched, [(0, PREFETCH), (PREFETCH, 2 * PREFETCH)])
        hits = [event for event in events if event["k"] == "hit"]
        self.assertTrue(hits, "the repeated seeks land on cached blocks")
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["repeated_bytes_total"], 0, "a block fetched once never repeats")
        self.assertEqual(totals["received_http_bytes"], 2 * PREFETCH)
        self.assertGreater(totals["cache_hit_bytes"], 0)

    def test_a_broken_sink_cannot_break_the_fetch(self):
        with self.probe_env():
            budget = self.cached_budget()
            budget.fetch(0, 31)
            with budget._probe._sink._lock:
                budget._probe._sink._handle.close()
            _end, data = budget.fetch(1024, 1055)
            budget.close_probe("done")
            self.assertEqual(len(data), 32)


if __name__ == "__main__":
    unittest.main()
