"""Etap 3A (T1/T8): the range probe measures repeated fetches without ever
changing what the gateway does, and the offline math splits received bytes into
unique and repeated parts per material, variant and task.

The report tool itself (``tools/report_range_repeats.py``) is covered by
``tests/test_report_range_repeats.py``; this file keeps the probe, the gateway
hooks and the Compose wiring that hands the flags to the two services. Every
test here runs in a temporary directory: no real transfer ledger, no database.
"""

import json
import os
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from common import range_probe
from tests.compose_loader import load_compose

from test_video_fingerprints_serving import (
    Completed,
    FingerprintHarness,
    PREFETCH,
    SIZE,
    VIDEO_ID,
)

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = (ROOT / "docker-compose.yml", ROOT / "compose.standalone.yml",
                 ROOT / "release" / "standalone" / "docker-compose.yml")
ENV_EXAMPLES = (ROOT / ".env.example", ROOT / "release" / "standalone" / ".env.example")
PROBE_FLAGS = ("RANGE_PROBE_ENABLED", "RANGE_PROBE_DIR", "RANGE_PROBE_MAX_LINES",
               "RANGE_PROBE_MAX_BYTES", "RANGE_PROBE_TTL_SECONDS")


def net(job, start, end, received, attempt=1, ts=1_767_000_000.0, mat="m1", conf=1):
    return {"v": range_probe.EVENT_VERSION, "k": "net", "job": job, "mat": mat,
            "ts": ts, "s": start, "e": end, "b": received, "a": attempt, "conf": conf}


def events_from(directory: Path) -> list[dict]:
    events, stats = range_probe.read_events([str(directory)])
    assert stats["bad_lines"] == 0, stats
    return events


class FakeRefund:
    """``refund_telegram_fingerprint_bytes`` without the shared daily ledger file."""

    def __init__(self):
        self.refunds = []

    def __call__(self, byte_count, **kwargs):
        self.refunds.append((byte_count, kwargs))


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

    def test_a_probe_with_no_directory_to_write_to_is_refused(self):
        # Enabled but nowhere to persist: neither an override nor a cache root.
        with patch.dict(os.environ, {range_probe.ENV_ENABLED: "1"}, clear=True):
            self.assertIsNone(range_probe.new_probe(video_id=VIDEO_ID))
            self.assertIsNone(range_probe.new_probe(video_id=None, cache_root="/tmp/cache"))

    def test_note_end_marks_the_task_closed_once(self):
        with TemporaryDirectory() as root:
            env = {range_probe.ENV_ENABLED: "1", range_probe.ENV_DIR: root}
            probe = range_probe.new_probe(video_id=VIDEO_ID, cache_id="j1", environ=env)
            for _ in range(3):
                probe.note_end("done")
            probe.note_end("ended")
            events = events_from(Path(root))
            self.assertEqual([event["k"] for event in events], ["fin"])
            self.assertEqual(events[0]["st"], "done")
            self.assertEqual(events[0]["job"], range_probe.job_ref("j1"))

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

    def test_a_byte_capped_sink_stops_before_the_file_grows_past_the_cap(self):
        with TemporaryDirectory() as root:
            probe = self.make(root, **{range_probe.ENV_MAX_BYTES: "4096"})
            self.assertIsNotNone(probe)
            for index in range(200):
                probe.note_network(index * 10, index * 10 + 10, 10, 1)
            events = events_from(Path(root))
            self.assertLess(len(events), 200, "the byte cap stopped the writer")
            self.assertGreater(len(events), 1)
            files = list(Path(root).glob("events-*.jsonl"))
            self.assertEqual(len(files), 1)
            self.assertLessEqual(files[0].stat().st_size, 4096)
            self.assertIn('"k":"sat"', files[0].read_text())

    def test_the_ttl_env_decides_which_event_files_a_new_sink_prunes(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            keep = directory / "events-111-keep.jsonl"
            drop = directory / "events-222-drop.jsonl"
            for path in (keep, drop):
                path.write_text("{}\n")
            now = time.time()
            os.utime(keep, (now - 600, now - 600))
            os.utime(drop, (now - 7200, now - 7200))
            self.make(directory, **{range_probe.ENV_TTL_SECONDS: "3600"})
            self.assertTrue(keep.exists(), "an hour of TTL keeps ten minutes")
            self.assertFalse(drop.exists(), "an hour of TTL drops two hours")

    def test_the_ttl_is_clamped_so_a_typo_cannot_erase_the_window(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            recent = directory / "events-333-recent.jsonl"
            recent.write_text("{}\n")
            self.make(directory, **{range_probe.ENV_TTL_SECONDS: "0"})  # clamped to the floor
            self.assertTrue(recent.exists(), "an impossible TTL is never honoured")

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

    def test_failed_attempts_are_separate_totals_from_responses(self):
        # A 0-byte attempt is a failed attempt: the summary must not let an
        # operator read it as a delivered response.
        events = [net("a", 0, 100, 0), net("a", 0, 100, 0), net("a", 0, 100, 100)]
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["http_responses"], 3)
        self.assertEqual(totals["http_attempts_failed"], 2)
        self.assertEqual(totals["received_http_bytes"], 100)
        self.assertEqual(totals["unique_http_bytes"], 100)
        self.assertEqual(totals["repeated_bytes_total"], 0)

    def test_a_line_with_unusable_field_types_is_counted_instead_of_crashing(self):
        # The writer is trusted, a file from a damaged or future build is not.
        with TemporaryDirectory() as root:
            victim = Path(root) / "events-1-aaaa.jsonl"
            lines = [
                {"v": 1, "k": "net", "mat": "m", "job": "j", "ts": 1, "s": 0, "e": 5,
                 "b": 5, "conf": 1},
                {"v": 1, "k": "net", "mat": "m", "job": "j", "ts": 1, "s": 0, "e": 5,
                 "b": "x", "conf": 1},          # not a number
                {"v": 1, "k": "net", "mat": ["m"], "job": "j", "ts": 1, "s": 0, "e": 5,
                 "b": 5, "conf": 1},            # unhashable material
                {"v": 1, "k": "hit", "mat": "m", "job": "j", "ts": "soon", "src": "disk",
                 "s": 0, "e": 5, "b": 5, "h": 5, "conf": 1},   # unreadable timestamp
                {"v": 1, "k": "fin", "mat": "m", "job": "j", "ts": 1, "st": 7,
                 "conf": 1},                    # state is not a string
            ]
            victim.write_text("".join(json.dumps(line) + "\n" for line in lines))
            events, stats = range_probe.read_events([root])
            self.assertEqual([event["k"] for event in events], ["net"])
            self.assertEqual(stats["bad_lines"], 4)
            totals = range_probe.summarize(events)["totals"]
            self.assertEqual(totals["received_http_bytes"], 5)

    def test_a_number_written_as_a_string_still_measures_the_same_bytes(self):
        with TemporaryDirectory() as root:
            (Path(root) / "events-1-aaaa.jsonl").write_text(json.dumps(
                {"v": 1, "k": "net", "mat": "m", "job": "j", "ts": "1767000000.5",
                 "s": "0", "e": "100", "b": "40", "a": "1", "conf": 1}) + "\n")
            events, stats = range_probe.read_events([root])
            self.assertEqual(stats["bad_lines"], 0)
            self.assertEqual(events[0]["b"], 40)
            self.assertEqual(events[0]["ts"], 1_767_000_000.5)
            self.assertEqual(range_probe.summarize(events)["totals"]["received_http_bytes"], 40)

    def test_a_path_listed_twice_never_doubles_the_measured_bytes(self):
        with TemporaryDirectory() as root:
            (Path(root) / "events-1-aaaa.jsonl").write_text(json.dumps(
                {"v": 1, "k": "net", "mat": "m", "job": "j", "ts": 1, "s": 0, "e": 100,
                 "b": 100, "a": 1, "conf": 1}) + "\n")
            single = Path(root) / "events-1-aaaa.jsonl"
            events, stats = range_probe.read_events([root, str(single), str(single)])
            self.assertEqual(stats["files"], 1)
            self.assertEqual(stats["duplicate_paths"], 2)
            self.assertEqual(range_probe.summarize(events)["totals"]["received_http_bytes"], 100)

    def test_several_process_files_merge_into_one_report(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            for name, job in (("events-1-aaa.jsonl", "a"), ("events-2-bbb.jsonl", "b")):
                (directory / name).write_text(json.dumps(net(job, 0, 100, 100)) + "\n")
            events, stats = range_probe.read_events([directory])
            self.assertEqual(stats["files"], 2)
            self.assertEqual(stats["lines"], 2)
            totals = range_probe.summarize(events)["totals"]
            self.assertEqual(totals["jobs"], 2)
            self.assertEqual(totals["repeated_bytes_total"], 100)

    def test_a_partial_last_line_is_coverage_not_a_crash(self):
        # Reading a file while its writer is still flushing can cut the tail;
        # the report then says so instead of failing.
        with TemporaryDirectory() as root:
            (Path(root) / "events-1-aaaa.jsonl").write_text(
                '{"v":1,"k":"net","mat":"m","job":"j","ts":1,"s":0,"e":5,"b":5,"conf":1}\n'
                '{"v":1,"k":"net","mat":"m","job":"j","ts":1,"s":5,"e":')
            events, stats = range_probe.read_events([root])
            self.assertEqual(len(events), 1)
            self.assertEqual(stats["bad_lines"], 1)

    def test_unparsable_lines_and_saturated_files_are_coverage_stats_not_errors(self):
        with TemporaryDirectory() as root:
            victim = Path(root) / "events-1-aaaa.jsonl"
            # v1 is still readable; only an unsupported version is a bad line.
            victim.write_text('{"v":1,"k":"net","mat":"m","job":"j","ts":1,"s":0,"e":5,'
                              '"b":5,"conf":1}\nnot-json\n{"v":3,"x":1}\n{"v":1,"k":"sat"}\n')
            events, stats = range_probe.read_events([root])
            self.assertEqual(len(events), 1)
            self.assertEqual(stats["bad_lines"], 2)
            self.assertEqual(stats["saturated_files"], 1)


class TestBudgetHooks(FingerprintHarness):
    """The gateway keeps working identically with the probe on; only events differ."""

    def setUp(self):
        super().setUp()
        # The suite must never create or move the shared daily transfer ledger, so
        # both the ledger path and the gateway's refund are local to the test.
        self.ledger_path = self.root / "telegram-fingerprint-daily-usage.json"
        self.stack.enter_context(patch.dict(os.environ, {
            "TELEGRAM_FINGERPRINT_USAGE_PATH": str(self.ledger_path)}))
        self.refunds = FakeRefund()
        self.module.refund_telegram_fingerprint_bytes = self.refunds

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
        # The fallback a cached task would use, and the directory other tests set:
        # neither may exist once the flag is off.
        self.assertFalse((self.root / "_probe").exists(),
                         "a disabled probe must not create the cache-root fallback")
        self.assertFalse((self.root / "probe").exists())
        self.assertEqual([path.name for path in self.root.rglob("events-*.jsonl")], [])
        with open(budget.usage_path, encoding="utf-8") as handle:
            self.assertEqual(sorted(json.load(handle)),
                             ["bytes_reserved", "total_size", "updated_at"])

    def test_a_disabled_probe_never_creates_an_explicit_directory(self):
        target = self.root / "elsewhere" / "probe"
        with self.probe_env(**{range_probe.ENV_DIR: str(target)}):
            os.environ.pop(range_probe.ENV_ENABLED, None)
            self.assertIsNone(range_probe.new_probe(video_id=VIDEO_ID, cache_id="job-1",
                                                    environ=os.environ))
            budget = self.cached_budget()
            budget.fetch(0, 31)
            budget.close_probe("done")
        self.assertFalse(target.exists())
        self.assertEqual([path.name for path in self.root.rglob("events-*.jsonl")], [])

    def test_the_events_land_next_to_the_range_cache_when_no_directory_is_set(self):
        with self.probe_env():
            os.environ.pop(range_probe.ENV_DIR, None)
            budget = self.cached_budget()
            budget.fetch(0, 31)
            budget.close_probe("done")
        fallback = self.root / "_probe"
        self.assertTrue(fallback.is_dir())
        self.assertEqual(fallback.stat().st_mode & 0o777, 0o700)
        events = events_from(fallback)
        self.assertEqual([event["k"] for event in events], ["meta", "resv", "net", "hit", "fin"])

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
        self.assertEqual([event["k"] for event in events if event["k"] in ("resv", "net")],
                         ["resv", "net", "resv", "net"],
                         "the retry booked the bytes it repeated")
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["received_http_bytes"], 2 * (PREFETCH - 16))
        self.assertEqual(totals["reserved_bytes"], 2 * PREFETCH)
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

    def test_three_tasks_on_one_material_repeat_across_tasks(self):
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

    def test_three_threads_measuring_one_block_write_whole_lines(self):
        # The sink is shared by every gateway instance in the process, so this is the
        # case the append-only writer exists for: concurrent tasks on one material
        # still yield parseable events and the same across-task repeat as the serial run.
        with self.probe_env():
            budgets = [self.cached_budget(cache_id=f"thread-{index}") for index in range(3)]
            failures = []

            def drive(budget):
                try:
                    budget.fetch(0, 31)
                    budget.close_probe("done")
                except BaseException as exc:  # reported on the main thread below
                    failures.append(exc)

            threads = [threading.Thread(target=drive, args=(budget,)) for budget in budgets]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
                self.assertFalse(thread.is_alive(), "a measuring fetch must not hang")
            self.assertEqual(failures, [])
        directory = self.root / "probe"
        events, stats = range_probe.read_events([directory])
        self.assertEqual((stats["bad_lines"], stats["unreadable_files"]), (0, 0), stats)
        lines = [json.loads(line) for path in sorted(directory.glob("events-*.jsonl"))
                 for line in path.read_text().splitlines() if line.strip()]
        self.assertEqual(len(lines), stats["lines"], "every line is one whole event")
        summary = range_probe.summarize(events)
        self.assertEqual(len(summary["materials"]), 1, "one material, three tasks")
        totals = summary["totals"]
        self.assertEqual(totals["jobs"], 3)
        self.assertEqual(totals["received_http_bytes"], 3 * PREFETCH)
        self.assertEqual(totals["repeated_bytes_total"], 2 * PREFETCH)
        self.assertEqual(totals["repeated_bytes_in_task"], 0)
        self.assertEqual(totals["repeated_bytes_across_tasks"], 2 * PREFETCH)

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
        self.assertEqual(totals["http_responses"], 1)
        self.assertEqual(totals["http_attempts_failed"], 1)
        # The global return went to the recorder, not to a real daily ledger.
        self.assertEqual([bytes_ for bytes_, _ in self.refunds.refunds], [PREFETCH])
        self.assertFalse(self.ledger_path.exists())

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

    def test_the_visual_sample_path_measures_the_block_it_fetches_once(self):
        # telegram_frame_samples drives the same gateway as pHash: two seeks across
        # one downloaded block are one network fetch, a cache hit and one close.
        self.subprocess.probe_range = (0, 2 * PREFETCH - 1)
        self.subprocess.frames = [Completed(stdout=b"\x00" * (160 * 90))]
        with self.probe_env(), patch("shutil.which", return_value="/usr/bin/ffmpeg"):
            samples = self.module.telegram_frame_samples(
                VIDEO_ID, [1.0, 2.0], cache_dir=str(self.root), cache_id="job-samples")
        self.assertEqual([len(sample) for sample in samples], [160 * 90, 160 * 90])
        events = events_from(self.root / "probe")
        fetched = sorted((event["s"], event["e"]) for event in events if event["k"] == "net")
        self.assertEqual(fetched, [(0, PREFETCH), (PREFETCH, 2 * PREFETCH)],
                         "each aligned block crossed the wire once")
        self.assertTrue([event for event in events if event["k"] == "hit"],
                        "the repeated seek is a cache hit, not a second fetch")
        self.assertEqual([event["st"] for event in events if event["k"] == "fin"], ["done"])
        totals = range_probe.summarize(events)["totals"]
        self.assertEqual(totals["repeated_bytes_total"], 0)
        self.assertEqual(totals["received_http_bytes"], 2 * PREFETCH)

    def test_a_broken_sink_cannot_break_the_fetch(self):
        with self.probe_env():
            budget = self.cached_budget()
            budget.fetch(0, 31)
            with budget._probe._sink._lock:
                budget._probe._sink._handle.close()
            _end, data = budget.fetch(1024, 1055)
            budget.close_probe("done")
            self.assertEqual(len(data), 32)


class TestDeploymentWiring(unittest.TestCase):
    """The standard deploy must be able to turn the probe on, and stay off by default.

    Every Compose service lists its environment explicitly, so a flag that is not in
    those lists can never be set from ``.env`` - which would make the measurement
    unusable on a supported installation.
    """

    def environment(self, path: Path, service: str) -> dict:
        services = load_compose(path)["services"]
        self.assertIn(service, services, f"{service} is not defined in {path.name}")
        mapping = {}
        for item in services[service].get("environment") or []:
            name, _, value = str(item).partition("=")
            mapping[name] = value
        return mapping

    def test_both_fetching_services_receive_every_probe_flag(self):
        for path in COMPOSE_FILES:
            for service in ("resolver", "sync"):
                with self.subTest(file=path.name, service=service):
                    env = self.environment(path, service)
                    for flag in PROBE_FLAGS:
                        self.assertIn(flag, env,
                                      f"{flag} is not passed to {service} in {path.name}")

    def test_the_compose_defaults_keep_the_probe_off(self):
        expected = {
            "RANGE_PROBE_ENABLED": "${RANGE_PROBE_ENABLED:-false}",
            "RANGE_PROBE_DIR": "${RANGE_PROBE_DIR:-}",
            "RANGE_PROBE_MAX_LINES": "${RANGE_PROBE_MAX_LINES:-50000}",
            "RANGE_PROBE_MAX_BYTES": "${RANGE_PROBE_MAX_BYTES:-8388608}",
            "RANGE_PROBE_TTL_SECONDS": "${RANGE_PROBE_TTL_SECONDS:-86400}",
        }
        for path in COMPOSE_FILES:
            for service in ("resolver", "sync"):
                with self.subTest(file=path.name, service=service):
                    env = self.environment(path, service)
                    for flag, value in expected.items():
                        self.assertEqual(env[flag], value, f"{flag} in {service} of {path.name}")

    def test_the_env_examples_document_the_probe_but_leave_it_off(self):
        for path in ENV_EXAMPLES:
            relative = str(path.relative_to(ROOT))
            with self.subTest(env_file=relative):
                text = path.read_text(encoding="utf-8")
                for flag in PROBE_FLAGS:
                    self.assertIn(flag, text, f"{flag} undocumented in {relative}")
                active = {line.partition("=")[0].strip() for line in text.splitlines()
                          if "=" in line and not line.strip().startswith("#")}
                self.assertFalse(active & set(PROBE_FLAGS),
                                 f"{relative} must not enable the probe for a fresh install")

    def test_the_values_a_default_deploy_produces_never_measure(self):
        container = {"RANGE_PROBE_ENABLED": "false", "RANGE_PROBE_DIR": ""}
        self.assertFalse(range_probe.probe_enabled(container))
        self.assertIsNone(range_probe.new_probe(cache_root="/cache", video_id=VIDEO_ID,
                                               cache_id="job-1", environ=container))


if __name__ == "__main__":
    unittest.main()
