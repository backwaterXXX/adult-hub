"""Synthetic-data tests for tools/fingerprint_queue_summary.py (stdlib only).

The tool is fail-closed: a non-JSON line, an invalid or incomplete record and
a duplicate id each fail the run with exit code 2 and no output, and error
messages name a position but never echo record data. Nothing is silently
dropped.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import fingerprint_queue_summary as fqs

TOOL = str(ROOT / "tools" / "fingerprint_queue_summary.py")
NOW = 1_700_000_000


def video(video_id, first_seen, has_hash=True, last=None, nxt=None):
    return {
        "id": video_id,
        "first_seen": first_seen,
        "has_hash": has_hash,
        "last_attempt_at": last,
        "next_attempt_at": nxt,
    }


def run_cli(args, stdin_text=""):
    return subprocess.run(
        [sys.executable, TOOL, *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(ROOT),
    )


class QueueSelectionTests(unittest.TestCase):
    def test_no_attempt_selected_when_due_now_is_zero(self):
        records = [
            video("telegram:1:waiting", 300, last=NOW - 100, nxt=NOW + 86_400),
            video("telegram:1:noattempt", 200),
            video("telegram:1:unhashed", 100, has_hash=False),
        ]
        selected, stats = fqs.select_queue(records, NOW, 10)
        self.assertEqual(stats["hashed_due_now"], 0)
        self.assertEqual(stats["hashed_waiting"], 1)
        self.assertEqual(stats["hashed_no_attempt"], 1)
        self.assertEqual(stats["no_hash"], 1)
        self.assertEqual(stats["eligible"], 1)
        self.assertEqual(stats["selected"], 1)
        self.assertEqual(stats["deferred_by_limit"], 0)
        self.assertEqual(stats["selected_no_attempt"], 1)
        self.assertEqual(stats["selected_due_now"], 0)
        self.assertEqual(selected, ["telegram:1:noattempt"])

    def test_boundary_next_attempt_equal_to_now_is_due(self):
        records = [video("telegram:1:edge", 100, last=NOW - 5, nxt=NOW)]
        selected, stats = fqs.select_queue(records, NOW, 10)
        self.assertEqual(stats["hashed_due_now"], 1)
        self.assertEqual(stats["hashed_waiting"], 0)
        self.assertEqual(selected, ["telegram:1:edge"])

    def test_next_attempt_after_now_is_waiting(self):
        records = [video("telegram:1:edge", 100, last=NOW - 5, nxt=NOW + 1)]
        selected, stats = fqs.select_queue(records, NOW, 10)
        self.assertEqual(stats["hashed_due_now"], 0)
        self.assertEqual(stats["hashed_waiting"], 1)
        self.assertEqual(stats["eligible"], 0)
        self.assertEqual(selected, [])

    def test_order_matches_sql_nulls_first_first_seen_desc_id_desc(self):
        records = [
            video("telegram:1:c", 50, last=300, nxt=NOW - 1),
            video("telegram:1:b", 200),
            video("telegram:1:a", 100),
            video("telegram:1:z", 999, last=500, nxt=NOW - 1),
            video("telegram:1:y", 999, last=500, nxt=NOW - 1),
            video("telegram:1:10", 1, last=700, nxt=NOW - 1),
            video("telegram:1:5", 1, last=700, nxt=NOW - 1),
        ]
        selected, stats = fqs.select_queue(records, NOW, 100)
        self.assertEqual(
            selected,
            [
                "telegram:1:b",   # NULLS FIRST, newest first_seen
                "telegram:1:a",   # NULLS FIRST, older first_seen
                "telegram:1:c",   # last_attempt_at 300
                "telegram:1:z",   # last 500, first_seen 999, id DESC
                "telegram:1:y",   # last 500, first_seen 999, id DESC
                "telegram:1:5",   # last 700, tie on first_seen, id DESC
                "telegram:1:10",  # last 700, tie on first_seen, id DESC
            ],
        )
        self.assertEqual(stats["selected"], 7)
        self.assertEqual(stats["eligible"], 7)

    def test_channel_filter_matches_12_but_not_123(self):
        records = [
            video("telegram:12:1", 100),
            video("telegram:123:1", 200),
            video("telegram:12:2", 300, last=NOW - 1, nxt=NOW + 10),
        ]
        selected, stats = fqs.select_queue(records, NOW, 10, channel_id="12")
        self.assertEqual(selected, ["telegram:12:1"])
        self.assertEqual(stats["eligible"], 1)
        self.assertEqual(stats["hashed_waiting"], 1)
        selected, stats = fqs.select_queue(records, NOW, 10, channel_id="123")
        self.assertEqual(selected, ["telegram:123:1"])
        self.assertEqual(stats["eligible"], 1)
        selected, stats = fqs.select_queue(records, NOW, 10)
        self.assertEqual(sorted(selected), ["telegram:123:1", "telegram:12:1"])
        self.assertEqual(stats["eligible"], 2)

    def test_limit_selects_prefix_in_sql_order_and_defers_rest(self):
        records = [video(f"telegram:1:{i}", i) for i in range(1, 5)]
        selected, stats = fqs.select_queue(records, NOW, 2)
        self.assertEqual(selected, ["telegram:1:4", "telegram:1:3"])
        self.assertEqual(stats["eligible"], 4)
        self.assertEqual(stats["selected"], 2)
        self.assertEqual(stats["deferred_by_limit"], 2)

    def test_empty_input(self):
        selected, stats = fqs.select_queue([], NOW, 100)
        self.assertEqual(selected, [])
        self.assertEqual(
            stats,
            {
                "no_hash": 0,
                "hashed_no_attempt": 0,
                "hashed_due_now": 0,
                "hashed_waiting": 0,
                "eligible": 0,
                "selected": 0,
                "deferred_by_limit": 0,
                "selected_no_attempt": 0,
                "selected_due_now": 0,
            },
        )

    def test_invalid_limit_rejected(self):
        for bad in (0, -1, "10", None, 1.5):
            with self.assertRaises(fqs.InputError):
                fqs.select_queue([], NOW, bad)

    def test_invalid_now_rejected(self):
        with self.assertRaises(fqs.InputError):
            fqs.select_queue([], "not-a-number", 10)


class FailClosedValidationTests(unittest.TestCase):
    """Every defect fails the run and names a position, never the record data."""

    def test_a_non_object_record_is_rejected(self):
        with self.assertRaises(fqs.InputError):
            fqs.select_queue(["not-a-dict"], NOW, 10)

    def test_missing_and_malformed_fields_are_rejected(self):
        mutations = (
            lambda record: record.pop("id"),
            lambda record: record.update(id="http://example/x"),
            lambda record: record.update(id="telegram::1"),
            lambda record: record.pop("first_seen"),
            lambda record: record.update(first_seen=True),
            lambda record: record.update(first_seen=1.5),
            lambda record: record.pop("has_hash"),
            lambda record: record.update(has_hash="true"),
            lambda record: record.pop("last_attempt_at"),
            lambda record: record.pop("next_attempt_at"),
            lambda record: record.update(last_attempt_at=123),
            lambda record: record.update(last_attempt_at=123, next_attempt_at=None),
            lambda record: record.update(last_attempt_at=1.5, next_attempt_at=2.5),
        )
        for mutate in mutations:
            record = video("telegram:1:ok", 100)
            mutate(record)
            with self.subTest(field=sorted(record)), self.assertRaises(fqs.InputError):
                fqs.select_queue([record], NOW, 10)

    def test_the_null_null_and_integer_integer_pairs_are_accepted(self):
        selected, stats = fqs.select_queue(
            [video("telegram:1:nulls", 100),
             video("telegram:1:ints", 90, last=NOW - 5, nxt=NOW - 1)],
            NOW, 10)
        self.assertEqual(stats["hashed_no_attempt"], 1)
        self.assertEqual(stats["hashed_due_now"], 1)
        self.assertEqual(stats["selected"], 2)
        self.assertEqual(stats["selected_no_attempt"], 1)

    def test_duplicate_ids_fail_the_run(self):
        with self.assertRaises(fqs.InputError):
            fqs.select_queue([video("telegram:1:dup", 100),
                              video("telegram:1:dup", 999)], NOW, 10)

    def test_the_error_message_never_echoes_record_data(self):
        secret = "telegram:1:secret-marker"
        for records in ([video(secret, 100), video(secret, 200)],
                        [{"id": secret}],
                        [video(secret, "not-a-number")]):
            with self.subTest(case=len(records)):
                with self.assertRaises(fqs.InputError) as caught:
                    fqs.select_queue(records, NOW, 10)
                self.assertNotIn(secret, str(caught.exception))

    def test_the_error_message_names_a_position(self):
        with self.assertRaises(fqs.InputError) as caught:
            fqs.select_queue([video("telegram:1:ok", 100),
                              video("telegram:1:ok", 200)], NOW, 10)
        self.assertIn("2", str(caught.exception))
        with self.assertRaises(fqs.InputError) as caught:
            fqs.select_queue([video("telegram:1:ok", 100), {"id": "telegram:1:x"}], NOW, 10)
        self.assertIn("position 2", str(caught.exception))


class CliTests(unittest.TestCase):
    def test_happy_path_json_without_identifiers(self):
        lines = [
            video("telegram:1:secret-a", 200),
            video("telegram:1:secret-b", 100, last=NOW - 10, nxt=NOW + 5),
            video("telegram:1:secret-c", 50, has_hash=False),
        ]
        stdin_text = "\n".join(json.dumps(r) for r in lines) + "\n"
        proc = run_cli(["--now", str(NOW), "--limit", "10"], stdin_text)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stats = json.loads(proc.stdout)
        self.assertEqual(stats["no_hash"], 1)
        self.assertEqual(stats["hashed_no_attempt"], 1)
        self.assertEqual(stats["hashed_waiting"], 1)
        self.assertEqual(stats["eligible"], 1)
        self.assertEqual(stats["selected"], 1)
        self.assertEqual(stats["deferred_by_limit"], 0)
        self.assertEqual(stats["selected_no_attempt"], 1)
        self.assertEqual(stats["selected_due_now"], 0)
        self.assertNotIn("telegram:1:secret", proc.stdout)
        self.assertNotIn("telegram:1:secret", proc.stderr)

    def test_channel_id_option(self):
        stdin_text = "\n".join(
            json.dumps(r)
            for r in [
                video("telegram:12:1", 100),
                video("telegram:123:1", 200),
            ]
        )
        proc = run_cli(["--now", str(NOW), "--channel-id", "12"], stdin_text)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stats = json.loads(proc.stdout)
        self.assertEqual(stats["eligible"], 1)
        self.assertEqual(stats["selected"], 1)

    def test_empty_stdin_outputs_zero_counters(self):
        proc = run_cli(["--now", str(NOW)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stats = json.loads(proc.stdout)
        self.assertEqual(sum(stats.values()), 0)

    def test_blank_lines_are_skipped_and_the_run_still_succeeds(self):
        stdin_text = "\n\n" + json.dumps(video("telegram:1:ok", 100)) + "\n\n"
        proc = run_cli(["--now", str(NOW)], stdin_text)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stats = json.loads(proc.stdout)
        self.assertEqual(stats["hashed_no_attempt"], 1)
        self.assertEqual(stats["selected"], 1)

    def test_default_limit_is_100(self):
        records = [video(f"telegram:1:{i}", i) for i in range(150)]
        stdin_text = "\n".join(json.dumps(r) for r in records)
        proc = run_cli(["--now", str(NOW)], stdin_text)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stats = json.loads(proc.stdout)
        self.assertEqual(stats["selected"], 100)
        self.assertEqual(stats["deferred_by_limit"], 50)

    def test_invalid_limit_fails_without_traceback(self):
        for bad in ("0", "-5", "abc"):
            proc = run_cli(["--now", str(NOW), "--limit", bad])
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("limit", proc.stderr.lower())
            self.assertNotIn("Traceback", proc.stderr)

    def test_missing_or_invalid_now_fails(self):
        proc = run_cli([], "")
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Traceback", proc.stderr)
        proc = run_cli(["--now", "abc"], "")
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Traceback", proc.stderr)

    def test_unknown_argument_fails(self):
        proc = run_cli(["--now", str(NOW), "--wat", "1"], "")
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("Traceback", proc.stderr)

    def test_error_message_does_not_echo_input(self):
        secret = "telegram:1:secret-marker"
        stdin_text = json.dumps(video(secret, 100)) + "\n"
        proc = run_cli(["--now", str(NOW), "--limit", "0"], stdin_text)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn(secret, proc.stderr)
        self.assertNotIn(secret, proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)


class CliFailClosedTests(unittest.TestCase):
    """A failed run exits non-zero with no partial output and no data leaked."""

    def test_a_non_json_line_fails_the_run_without_output(self):
        stdin_text = json.dumps(video("telegram:1:ok", 100)) + "\nnot json\n"
        proc = run_cli(["--now", str(NOW)], stdin_text)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "", "a failed run prints no partial result")
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("line 2", proc.stderr)
        self.assertNotIn("telegram:1:ok", proc.stderr)

    def test_a_duplicate_id_fails_the_run(self):
        stdin_text = "\n".join(
            [
                json.dumps(video("telegram:1:dup", 100)),
                json.dumps(video("telegram:1:dup", 900)),
                json.dumps(video("telegram:1:ok", 200)),
            ]
        ) + "\n"
        proc = run_cli(["--now", str(NOW)], stdin_text)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertNotIn("telegram:1:dup", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_an_incomplete_record_fails_the_run(self):
        stdin_text = json.dumps({"id": "telegram:1:x"}) + "\n"
        proc = run_cli(["--now", str(NOW)], stdin_text)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertNotIn("Traceback", proc.stderr)

    def test_missing_timestamp_keys_fail_the_run(self):
        record = video("telegram:1:x", 100)
        del record["next_attempt_at"]
        proc = run_cli(["--now", str(NOW)], json.dumps(record) + "\n")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_a_malformed_line_after_valid_ones_still_fails_the_run(self):
        stdin_text = "\n".join(
            [
                json.dumps(video("telegram:1:ok-a", 100)),
                json.dumps(video("telegram:1:ok-b", 200)),
                "{ broken",
            ]
        ) + "\n"
        proc = run_cli(["--now", str(NOW)], stdin_text)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stdout, "",
                         "earlier valid lines produce no partial counter output")


if __name__ == "__main__":
    unittest.main()
